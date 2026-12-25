"""CoDD template generator driven by wave_config."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from difflib import SequenceMatcher, unified_diff
from functools import partial
import heapq
import json
from pathlib import Path, PurePosixPath
import re
import subprocess  # noqa: F401 — kept: tests monkeypatch ``generator.subprocess.run``
import sys
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Callable

import yaml

from codd.acceptance_evidence import acceptance_settings
from codd.ai_invoke import (
    DEFAULT_AI_COMMAND,
    invoke_ai,
    invoke_file_writing_agent,
    is_file_writing_agent,
    resolve_ai_command,
)
from codd.config import load_project_config
from codd.design_consistency import (
    BEHAVIOR_ANCHOR_ID,
    BehaviorCase,
    BehaviorContract,
    BehaviorReference,
    CONTRACT_GUIDANCE,
    DesignConsistencyError,
    DesignDisagreement,
    _body_lines,
    _contract_blocks,
    _depends_on,
    _planned_spec_owners,
    StrictDesignLoader,
    behavior_anchor_ids,
    behavior_prose_lines,
    design_consistency_disabled,
    enforce_design_consistency,
    has_behavior_contract,
    has_other_operation_flow_owner,
    has_planned_behavior_owners,
    is_behavior_document,
    is_behavior_owner_document,
    is_managed_behavior_document,
    parse_behavior_contract,
    strip_behavior_anchors,
    validate_document_role,
    validate_operation_flow_update,
    without_behavior_contract,
)
from codd.e2e_harness import resolve_e2e_harness
from codd.frontmatter import (
    RESTORATION_METADATA_KEYS, codd_block, design_operation_flow, design_prompt_excerpt, design_reader_text,
    has_operation_flow_mirror, parse_frontmatter, read_frontmatter, render_frontmatter,
)
from codd.languages import resolve_test_framework_guidance
from codd.path_safety import resolve_project_path
from codd.project_types import (
    ProjectCapabilities,
    available_test_assets,
    can_provision_test_packages,
    effective_e2e_modality,
    load_capabilities,
    render_console_entry_guidance,
    resolve_configured_layout,
    resolve_project_type,
    validate_declared_test_environment,
)
from codd.requirement_appendix import protect_requirement_appendix, with_requirement_appendix
from codd.requirement_reconciliation import discover_requirement_docs, requirement_reconciliation_settings
from codd.requirements_meta import normalize_operation_flow, operation_flow_operations, ui_pattern_choices
from codd.test_environment import (
    EnvironmentDocumentRole,
    MissingTestEnvironment,
    parse_generated_test_environment,
    resolve_test_environment_documents,
)
from codd.verifiable_behavior_audit import (
    VB_BLOCKER_SCOPE_GUIDANCE,
    VB_TEST_EXECUTION_GUIDANCE,
    _DEFAULT_VB_DOC_DIR,
    _design_dod_ids,
    discover_vb_documents,
    is_canonical_vb_doc,
)

if TYPE_CHECKING:
    from codd.lexicon import ProjectLexicon


# Full-capability profile used as the backward-compatible default when a project
# does NOT declare a project type. Historically the generation pipeline assumed a
# web application unconditionally (UI + HTTP + browser E2E + long-running server),
# so an untyped/legacy project must keep producing exactly that output. Only when
# a project explicitly configures a known type do we switch to type-appropriate
# capabilities (e.g. a `cli` project drops browser E2E and server startup).
WEB_FALLBACK_CAPABILITIES = ProjectCapabilities(
    user_interface=True,
    network_surface="http",
    e2e_modality="browser",
    long_running_service=True,
)


# DEFAULT_AI_COMMAND moved to codd.ai_invoke (re-exported above for compat).
DEFAULT_RELATION = "depends_on"
DEFAULT_SEMANTIC = "governance"
# Bounded regeneration attempts when a generated body fails output validation.
# Overridable per project via `generate.body_retry.max_retries` in codd.yaml.
DEFAULT_BODY_MAX_RETRIES = 2
DESIGN_RECONCILIATION_LOG = Path(".codd/audit/design-reconciliations.jsonl")
DESIGN_RECONCILIATION_FAILURE_LOG = Path(".codd/audit/design-reconciliation-failures.jsonl")
DOC_TYPE_BY_DIR = {
    "requirements": "requirement",
    "design": "design",
    "detailed_design": "design",
    "plan": "plan",
    "governance": "governance",
    "test": "test",
    "operations": "operations",
}
TYPE_SECTIONS = {
    "requirement": ["Overview", "Scope", "Open Questions"],
    "design": ["Overview", "Architecture", "Open Questions"],
    "plan": ["Overview", "Milestones", "Risks"],
    "governance": ["Overview", "Decision Log", "Follow-ups"],
    "test": ["Overview", "Acceptance Criteria", "Failure Criteria"],
    "operations": ["Overview", "Runbook", "Monitoring", "CI/CD Pipeline Generation Meta-Prompt"],
    "document": ["Overview", "Details", "Open Questions"],
}
DETAILED_DESIGN_SECTIONS = [
    "Overview",
    "Mermaid Diagrams",
    "Ownership Boundaries",
    "Implementation Implications",
    "Open Questions",
]

# Shared design-time guidance injected into design-document prompts. Both the
# greenfield generator and the brownfield restorer import this single definition
# so restored docs carry the same operation_flow / operational-behavior structure
# as generated ones (single source of truth — never copy-paste these lines).
OPERATIONAL_BEHAVIOR_MODEL_BLOCK = [
    "",
    "Operational Behavior Model (DESIGN-TIME, CRITICAL):",
    "- Do not postpone operational workflow discovery to E2E generation. The design document must define the actor/action/state/outcome model before implementation planning.",
    "- If dependency documents describe actors, permissions, mutable commands, measured/observed events, automatic triggers, thresholds, timers, callbacks, derived or aggregate read models, latest/last/resume state, cross-actor visibility, lifecycle states, or external side effects, include a `### Operational Behavior Model` subsection in the appropriate required section.",
    "- In that subsection, include one fenced YAML block with top-level `operation_flow:`. CoDD reads this block from the document body, so downstream implementation and E2E generation share the same source of truth.",
    "- The `operation_flow.operations` entries must be generic and implementation-ready: `id`, `actor`, `verb`, `target`, `trigger`, `preconditions`, `expected_outcomes`, and, when applicable, `forbidden_actors`, `visible_to`, `route`/`path`, `ui_pattern`, lifecycle `from_state`/`to_state`, `measurement_source`, `durable_state`, `readback`, `consumer_surfaces`, `threshold`, `boundary_cases`, and `dod_obligations`.",
    "- For each non-trivial operation, include machine-checkable `dod_obligations` with stable `id` and concrete text derived from the requirements/design. Each obligation must be assertable by an E2E runner without human judgment; avoid vague wording such as 'works correctly', 'reasonable', or 'properly'.",
    "- For passive or automatic behavior, name the actor-facing public trigger (for example a user action, stream event, timer, callback, or system observation). A manual admin shortcut or direct storage write is not the same operation unless the requirements declare it as the public surface.",
    "- Enumerate operational obligations across these MECE axes before coding: happy path, persistence/readback, permission boundary, terminal-state guard, cross-actor reflection, derived-state/read-model chain, and threshold/boundary behavior.",
    "- This is not an E2E scenario list. E2E tests are only evidence generated later from the design-time operation model.",
    "",
    "Actor-Facing Surface/Copy Obligations (DESIGN-TIME, CRITICAL):",
    "- If dependency documents describe user-facing surfaces, roles/actors, navigation, onboarding/authentication, or visible user copy, define the actor-facing surface/copy obligations before implementation planning.",
    "- For each relevant surface, state its purpose, primary audience/actor, allowed actions/navigation, forbidden actions/navigation, required visible copy intent, and forbidden copy patterns.",
    "- User-visible copy must use the audience's job-to-be-done language. Do not expose implementation rationale, internal process notes, demo/test/sample labels, environment assumptions, or hidden authority-boundary explanations unless the audience's explicit task is to administer those boundaries.",
    "- Entry or pre-authentication surfaces must not expose ambiguous role-resolved or protected navigation; navigation must match the surface purpose and current access state.",
    "- When requirements use internal role identifiers and business/user-facing role names, prefer the business/user-facing labels in visible copy and document the mapping.",
]


def _operation_flow_field_list(capabilities: ProjectCapabilities) -> str:
    """Build the optional operation-flow field enumeration for a capability set.

    `route`/`path` & `ui_pattern` only make sense when the project exposes an
    HTTP surface or a user interface; a CLI operation's surface is a command, so
    we substitute generic `entry_point`/`invocation` fields instead.
    """

    if capabilities.network_surface == "http" or capabilities.user_interface:
        surface_fields = "`route`/`path`, `ui_pattern`, "
    else:
        surface_fields = "`entry_point`/`invocation`, "
    return (
        "- The `operation_flow.operations` entries must be generic and "
        "implementation-ready: `id`, `actor`, `verb`, `target`, `trigger`, "
        "`preconditions`, `expected_outcomes`, and, when applicable, "
        "`forbidden_actors`, `visible_to`, "
        f"{surface_fields}lifecycle `from_state`/`to_state`, "
        "`measurement_source`, `durable_state`, `readback`, "
        "`consumer_surfaces`, `threshold`, `boundary_cases`, and "
        "`dod_obligations`."
    )


def build_operational_behavior_model_block(
    capabilities: ProjectCapabilities | None = None,
    *,
    include_actor_facing: bool = True,
) -> list[str]:
    """Build the design-time Operational Behavior Model guidance for a capability set.

    The universal operation_flow contract (id/actor/verb/target/trigger/
    preconditions/expected_outcomes/lifecycle/measurement/durable_state/readback/
    boundary_cases/dod) is ALWAYS emitted. UI/route-specific guidance is
    conditional:

    * route/path & ui_pattern emphasis only when ``network_surface == "http"`` or
      ``user_interface`` (otherwise described as generic entry_point/invocation).
    * the "Actor-Facing Surface/Copy Obligations" block only when
      ``user_interface`` is true.

    When ``capabilities`` is ``None`` the full backward-compatible (web) block is
    returned — identical to the legacy ``OPERATIONAL_BEHAVIOR_MODEL_BLOCK``.
    """

    if capabilities is None:
        capabilities = WEB_FALLBACK_CAPABILITIES

    block = [
        "",
        "Operational Behavior Model (DESIGN-TIME, CRITICAL):",
        "- Do not postpone operational workflow discovery to E2E generation. The design document must define the actor/action/state/outcome model before implementation planning.",
        "- If dependency documents describe actors, permissions, mutable commands, measured/observed events, automatic triggers, thresholds, timers, callbacks, derived or aggregate read models, latest/last/resume state, cross-actor visibility, lifecycle states, or external side effects, include a `### Operational Behavior Model` subsection in the appropriate required section.",
        "- In that subsection, include one fenced YAML block with top-level `operation_flow:`. CoDD reads this block from the document body, so downstream implementation and E2E generation share the same source of truth.",
        _operation_flow_field_list(capabilities),
        "- For each non-trivial operation, include machine-checkable `dod_obligations` with stable `id` and concrete text derived from the requirements/design. Each obligation must be assertable by an E2E runner without human judgment; avoid vague wording such as 'works correctly', 'reasonable', or 'properly'.",
        "- For passive or automatic behavior, name the actor-facing public trigger (for example a user action, stream event, timer, callback, or system observation). A manual admin shortcut or direct storage write is not the same operation unless the requirements declare it as the public surface.",
        "- Enumerate operational obligations across these MECE axes before coding: happy path, persistence/readback, permission boundary, terminal-state guard, cross-actor reflection, derived-state/read-model chain, and threshold/boundary behavior.",
        "- This is not an E2E scenario list. E2E tests are only evidence generated later from the design-time operation model.",
    ]

    if capabilities.user_interface and include_actor_facing:
        block.extend(_ACTOR_FACING_SURFACE_COPY_BLOCK)

    return block


_ACTOR_FACING_SURFACE_COPY_BLOCK = [
    "",
    "Actor-Facing Surface/Copy Obligations (DESIGN-TIME, CRITICAL):",
    "- If dependency documents describe user-facing surfaces, roles/actors, navigation, onboarding/authentication, or visible user copy, define the actor-facing surface/copy obligations before implementation planning.",
    "- For each relevant surface, state its purpose, primary audience/actor, allowed actions/navigation, forbidden actions/navigation, required visible copy intent, and forbidden copy patterns.",
    "- User-visible copy must use the audience's job-to-be-done language. Do not expose implementation rationale, internal process notes, demo/test/sample labels, environment assumptions, or hidden authority-boundary explanations unless the audience's explicit task is to administer those boundaries.",
    "- Entry or pre-authentication surfaces must not expose ambiguous role-resolved or protected navigation; navigation must match the surface purpose and current access state.",
    "- When requirements use internal role identifiers and business/user-facing role names, prefer the business/user-facing labels in visible copy and document the mapping.",
]


def _resolve_generation_capabilities(
    config: dict[str, Any] | None,
    project_root: Path | None,
) -> ProjectCapabilities:
    """Resolve the capabilities the generation prompts should adapt to.

    Reads the configured project type from ``required_artifacts.project_type`` or
    ``project.type`` (the same keys the artifact deriver / completeness auditor
    consult) and loads its capability profile. When NO project type is
    configured we return the full-capability web fallback so legacy/untyped
    projects keep producing today's web-style prompts (backward compatibility).
    """

    if not isinstance(config, dict):
        return WEB_FALLBACK_CAPABILITIES

    configured = ""
    required_artifacts = config.get("required_artifacts")
    if isinstance(required_artifacts, dict):
        configured = str(required_artifacts.get("project_type") or "").strip().lower()
    if not configured:
        project_section = config.get("project")
        if isinstance(project_section, dict):
            configured = str(project_section.get("type") or "").strip().lower()
    if not configured:
        configured = str(config.get("project_type") or "").strip().lower()

    if not configured:
        # Untyped project: preserve the historical web-application behavior.
        return WEB_FALLBACK_CAPABILITIES

    resolved, _reason = resolve_project_type(configured, None, project_root)
    capabilities = load_capabilities(resolved, project_root)

    # ENVELOPE ALIGNMENT (K3): the STATIC ``e2e_modality`` capability never consults
    # the surfaces THIS project excluded. Resolve the LayoutProfile (same inputs as
    # the layout-placement contract projection below) and downgrade the modality when
    # the surface that BACKS it is excluded — so a pure library that dropped the
    # CLI-backing runnable-entrypoint is not prompted for CLI-subprocess e2e tests it
    # cannot satisfy. Data-driven join (no stack literal); fail-safe to the loaded
    # modality on any resolution error, so this single seam cascades to every
    # e2e-modality prompt branch (test-strategy meta-prompt, test-code prompt, and the
    # implement prompt) without touching them.
    try:
        profile = resolve_configured_layout(config, project_root)
        effective = effective_e2e_modality(capabilities, profile)
        if effective != capabilities.e2e_modality:
            capabilities = replace(capabilities, e2e_modality=effective)
    except Exception:  # noqa: BLE001 — a resolution failure keeps the loaded modality.
        pass
    return capabilities


def _resolve_project_language(config: dict[str, Any] | None) -> str | None:
    """Resolve the project's host language for language-aware harness selection.

    Reads ``project.language`` from ``codd.yaml`` (the same key the scanner
    consults, where it defaults to ``python``). Returns ``None`` when no config /
    language is present so callers keep legacy (language-unknown) behavior — a
    ``None`` language never switches the browser E2E harness away from Playwright.
    """

    if not isinstance(config, dict):
        return None
    project_section = config.get("project")
    if not isinstance(project_section, dict):
        return None
    language = project_section.get("language")
    if not isinstance(language, str):
        return None
    normalized = language.strip().lower()
    return normalized or None


def _resolve_layout_placement_contract(
    config: dict[str, Any] | None, project_root: Path | None
) -> str:
    """Pre-render the harness-owned layout-placement CONTRACT for the generation prompt.

    Resolved ONCE per wave (``resolve_layout_profile`` may touch disk to derive the
    package name from the actual tree) and threaded as a plain STRING into every
    prompt builder, so the builders stay pure (no disk I/O inside a prompt builder).
    Projects the SAME :class:`~codd.project_types.LayoutProfile` the scaffold + the
    output-path fence read: the owned test root / source root / scaffold-owned config
    files. This is the GENERATE-stage twin of the implement-stage injection in
    :func:`codd.implementer._build_implementation_prompt`; without it the design docs
    themselves freelance a sibling test dir (``test/``) that the fence later drops.

    Returns ``""`` when ``project_root``/``config`` is unavailable or the stack has no
    resolved layout (Go), and NEVER raises — a projection failure must never break
    generation.
    """
    if project_root is None or not isinstance(config, dict):
        return ""
    try:
        from codd.project_types import render_layout_placement_contract

        project = config.get("project") if isinstance(config.get("project"), dict) else {}
        profile = resolve_configured_layout(config, project_root)
        placement = render_layout_placement_contract(profile)
        # NAMESPACE- and MODULE-SPECIFIER-coherence contracts (both profile-
        # declared) ride the same pre-rendered string: the design docs are where
        # an import/namespace convention is first written down, so pinning it at
        # GENERATE prevents the split the implement-stage oracle would otherwise
        # only catch after the fact. Each is ""/None for every profile that
        # doesn't declare it, so non-declaring languages are unaffected:
        #   * namespace       — csharp4 exprcalc dogfood 2026-07-11 (CS0234 ×34,
        #                        {package_name}-substituted).
        #   * module_specifier — S3 TS greenfield NodeNext dogfood 2026-07-12
        #                        (relative imports missing `.js` → TS2835 ×30).
        from codd.languages import (
            resolve_module_specifier_guidance,
            resolve_namespace_guidance,
        )

        language = project.get("language") if isinstance(project, dict) else None
        namespace = resolve_namespace_guidance(
            language,
            package_name=getattr(profile, "package_name", None),
        )
        module_specifier = resolve_module_specifier_guidance(language)
        blocks = [b for b in (placement, namespace, module_specifier) if b]
        return "\n\n".join(blocks)
    except Exception:  # noqa: BLE001 — a projection failure must never break generation.
        return ""


# Test-doc traceability guidance — applies to every project type regardless of
# capabilities (unit + integration coverage, traceability, operation_flow). It
# is ROLE-AWARE: exactly one generated test document (the canonical doc,
# ``docs/test/test_strategy.md`` / node ``test:test-strategy``) owns the
# verifiable-behavior id namespace and declares every VB once in a first-column
# ``VB-*`` table. Every other test document (e.g. acceptance_criteria.md) is
# reference-only: it must NOT mint a parallel ``VB-*`` table — it references the
# canonical ids in a later column. This prevents two docs from declaring the
# same numeric id with different semantics, which makes 100% VB coverage
# structurally impossible (the implementer can only mark one id per behavior).
_DOD_SCENARIO_GUIDANCE = (
    "- For every stable `id` the owning design explicitly declares in `operation_flow` under `dod_obligations`, "
    "write a standalone `obligation=<id>` in the scenario cell (third column or later) of each VB row that "
    "verifies it. Use plain text or backticks, outside URLs, link destinations, HTML tags and comments. "
    "Use exact, case-sensitive ids. Double-quote ids with spaces or special characters (e.g. `obligation=\"two words\"`) "
    "and escape table pipes as `\\|`. Separate obligation labels with whitespace, <br>, commas (including 、 and ，), "
    "colons or parentheses. After an id and a comma, the next word counts as an id even without `obligation=`. "
    "For multiple scenarios in one cell, keep all scenarios and ids. Use whitespace or <br> between the last id "
    "and the next scenario name, never a comma (e.g. Pack `obligation=a, b` <br> Ship `obligation=c`). "
    "Each id must appear at least once and multiple VB rows may reference the same id. Do not copy the obligation text."
)
_TEST_DOC_CANONICAL_VB_HEAD = [
    "",
    "Design-to-test traceability (CRITICAL — this is the CANONICAL verifiable-behavior registry):",
    "- This document is the single canonical owner of the verifiable-behavior (VB) id namespace for the project. Declare EVERY verifiable behavior here exactly once; no other test document may declare VB ids.",
    "- Before defining test scenarios, enumerate ALL verifiable behaviors from the dependency design documents. A verifiable behavior is any system action, state transition, or output that the design specifies and that can be asserted in a test.",
    "- Also enumerate verifiable behaviors directly from the requirements documents, including requirements that no dependency design document covers.",
    "- Every verifiable behavior must map to at least one test scenario — if a design document specifies a transition chain (e.g. action → intermediate state → final state), each link in the chain requires a separate assertion.",
    "- Include a traceability section that lists each verifiable behavior and its corresponding test scenario(s). Flag any behavior that lacks coverage.",
    "- Write that traceability section as a Markdown table whose FIRST column is a stable verifiable-behavior id of the form `VB-<id>` (e.g. `VB-01`, `VB-AUTH-02`), one row per verifiable behavior. Header wording and language are free; CoDD machine-parses the `VB-` id in the first cell (`codd test audit`), so never merge multiple behaviors into one row and never omit the id column.",
    _DOD_SCENARIO_GUIDANCE,
    "- Each VB id must be ATOMIC — name exactly one behavior. Never use range or list shorthand in an id (no `VB-EVAL-02..06`, no `VB-02,03`, no `VB-02〜06`); write one row with a distinct atomic id per behavior instead. A range id cannot be honestly covered by a single test marker, and its members would read as permanently uncovered.",
    "- Declare each behavior under exactly one stable id; do not split one behavior across two ids or reuse an id for two different behaviors.",
    "- A VB id is IMMUTABLE once issued: never renumber, rename, or repurpose an existing id in a later revision. Downstream test markers (`codd: covers vb=<id>`) bind to the id, so changing it silently orphans every test that covered it. To retire a behavior, remove its row; to add one, mint a fresh id.",
    "- Express each VB row as an OBSERVABLE input→consequence at the system's PUBLIC surface: what a caller/user does (input, invocation, event) and the consequence they can observe (return value, raised error, emitted output, produced artifact, persisted-then-read-back state). A property that can only be checked by reaching into private/internal state with no public-surface consequence is NOT a verifiable behavior — do not give it a VB row; capture it in the design prose instead. This keeps every declared id provable by a test that runs the system and asserts on what it observes, never by an assertion disconnected from execution.",
    "- A design obligation whose outcome has no caller-facing surface (for example a record that is persisted and never shown to any actor) still gets its own VB rows: express each as the triggering public action and the persisted state read back through the verification means the design designates.",
    "- Declare a VB for every outcome the project's tests can observe by running the system, even through an external system or in a required environment. Where setup is flexible, choose a setup this run can provide using declared resources, preserving the event, conditions and measurements required by the requirements and owning design. Cover both obtaining and checking the result regardless of tool or measurement method. The sole exception is the part that requires an independent external record no project test can obtain by exercising the system. Keep that part out of the VB table and state it in prose as an acceptance or release criterion with the required record and explicit pass/fail criteria.",
    "- Treat design-time `operation_flow` records as the authoritative source for operational test obligations. Do not invent E2E-only behavior that is absent from requirements or design; instead flag missing design obligations.",
    "- For expectations owned elsewhere, identify the relevant entry by citing the owning document and its section "
    "or specification ID without reproducing the owner's statements or mapping table rows in any section. "
    "Keep each VB's input, observable outcome and scenario, and follow the specified comparison rules, "
    "matching fixed values exactly.",
]

# On managed projects the canonical registry counts what was asked for, not what a
# design added on the way. Each entry replaces the legacy line with the same prefix.
_TEST_DOC_WITHIN_REQUIREMENTS_VB_LINES = {
    "- Before defining test scenarios, enumerate ALL verifiable behaviors from the dependency design documents.": (
        "- Before defining test scenarios, enumerate ALL verifiable behaviors: every system action, state transition, "
        "or output that the requirements or recorded decisions state or necessarily imply and that can be asserted in "
        "a test. Use the dependency design documents for how each one is realized and observed. A detail that only a "
        "design document introduces, with no requirement or recorded decision behind it, gets no VB row of its own "
        "unless the design declares it under `dod_obligations`; assert it inside the VB of the requirement it "
        "realizes. This rule decides which behaviors get a VB row and takes precedence over the general "
        "verification-condition guidance above."
    ),
    "- Declare a VB for every outcome the project's tests can observe": None,
}


def _within_requirements_vb_head(head: list[str]) -> list[str]:
    lines = []
    for line in head:
        for prefix, replacement in _TEST_DOC_WITHIN_REQUIREMENTS_VB_LINES.items():
            if line.startswith(prefix):
                line = replacement or line.replace("every outcome", "every required outcome", 1)
                break
        lines.append(line)
    return lines


_TEST_DOC_REFERENCE_VB_HEAD = [
    "",
    "Design-to-test traceability (CRITICAL — this document is REFERENCE-ONLY for verifiable behaviors):",
    "- The canonical verifiable-behavior (VB) registry lives in `docs/test/test_strategy.md`. This document MUST NOT declare VB ids and MUST NOT contain any Markdown table whose FIRST column is a `VB-*` id.",
    "- Use your own first-column ids appropriate to this document (e.g. `AC-01` for acceptance criteria, or a requirement id). Reference the canonical VB ids only in a LATER column, e.g. a column headed `Canonical VBs` listing `VB-07, VB-29`.",
    "- Concretely: a traceability/mapping table here looks like `| AC ID | Acceptance criterion | Canonical VBs |`, never `| VB-01 | ... |`. CoDD machine-parses any first-cell `VB-*` as a declaration, so a `VB-*` first column here would collide with the canonical registry.",
    "- Do not restate or renumber the canonical VB table; map your acceptance criteria / requirements to the existing canonical VB ids instead.",
    "- Treat design-time `operation_flow` records as the authoritative source for operational test obligations. Do not invent behavior that is absent from requirements or design; instead flag missing design obligations.",
]


TEST_CERTIFICATE_RULE = (
    "- A test-only TLS certificate that tests expect to be valid (for a local HTTPS or mail server the tests start) "
    "MUST become valid well before it is issued (for example, a day earlier) and stay valid beyond the run, "
    "so a system clock adjusted during the run cannot make it not yet valid; "
    "certificates whose validity a test deliberately limits or breaks (invalid, expired, short-lived or rotated) are exempt."
)


REJECTED_INPUTS_RULE = (
    "- For new rejection tests, you may loop over all inputs in one scenario only if you assert "
    "rejection and unchanged state for each input. Run cases that change the clock last. "
    "Keep every VB, input and boundary case, including during repairs. "
    "Never merge existing tests or change their case IDs during repair."
)


_E2E_EXECUTION_CONDITIONS = (
    "Under '## 2. Acceptance Criteria', state the applicable E2E execution conditions "
    "briefly as design facts."
)
_WEB_E2E_SERVER_CONDITIONS = (
    "- E2E tests for web applications require a running server. State how the real application starts "
    "(build/import, start, wait for readiness) and stops, including on failure.",
    "- Bind the server under test to a loopback port chosen at runtime (an unused ephemeral port), "
    "never a fixed port number, so a leftover or concurrent server cannot collide with it.",
    "- The readiness check MUST prove that the server answering is the one this run started "
    "(for example, a per-run token the server reports, or the address the started process itself reports), "
    "not merely that some server answers on that address.",
)
_E2E_DATA_CONDITIONS = (
    "- Describe the project's concrete test data sources, scope of isolation, and resources to clean up."
)
_E2E_PRECONDITION_SETUP = (
    "- Describe any preconditions each scenario needs and how they are established. For stored records "
    "that the application can create and a scenario needs but does not exercise, specify the lightest setup that leaves the same stored data as the application would write, "
    "within the stated isolation and cleanup; when no such setup exists, they are created through the "
    "application. State that every step the design requires a scenario to exercise goes through its real "
    "entry point or trigger."
)
_E2E_COVERAGE_AXES = (
    "- Describe end-to-end evidence for design-time `operation_flow` and "
    "verifiable behaviors. Cover positive, negative, persistence/readback, permission-boundary, "
    "terminal-state, cross-actor-reflection, derived-state/read-model chain, and threshold/boundary "
    "cases when the design declares those axes."
)
_E2E_DERIVED_COVERAGE = (
    "- For measured or observed behavior, list evidence for the producer -> durable state/event -> "
    "derived value/read model -> consumer surface chain."
)
_E2E_BOUNDARY_COVERAGE = (
    "- For thresholds, percentages, counts, durations, scores, and latest/last/resume rules, "
    "include below/at/above-boundary assertions where feasible."
)
_E2E_COPY_COVERAGE = (
    "- Actor-facing surface/copy coverage: Verify that required visible labels/copy "
    "are present, forbidden actions/links/copy patterns are absent, and any actor-specific wording "
    "matches the design."
)
_WEB_E2E_DOMAIN_DECOMPOSITION = (
    "- MECE domain decomposition: Split E2E tests into non-overlapping behavioral domains. "
    "Each file owns exactly one domain."
)
_E2E_OUTPUT_FILE_MAPPING = "- Output file mapping: Specify a table mapping each domain to its output file path"


def _python_http_e2e_doc_lines() -> list[str]:
    """Coverage and execution conditions for a Python ``pytest`` HTTP E2E harness."""

    return [
        _E2E_COVERAGE_AXES,
        "- For HTTP scenarios that create or update state, include readback on a subsequent request.",
        _E2E_DERIVED_COVERAGE,
        _E2E_BOUNDARY_COVERAGE,
        _E2E_COPY_COVERAGE,
        "",
        _E2E_EXECUTION_CONDITIONS,
        "- End-to-end tests MUST use Python with `pytest` and drive the application over HTTP. "
        "Do NOT use Playwright/Cypress, write TypeScript/JavaScript, or emit `.spec.ts`/`.ts` files.",
        *_WEB_E2E_SERVER_CONDITIONS,
        "- Specify the pytest fixture that starts and stops the server. No background server "
        "process may survive the test session.",
        _E2E_DATA_CONDITIONS,
        _E2E_PRECONDITION_SETUP,
        "- Specify `tests/e2e/helpers/` or the E2E `conftest.py` as the shared helper location.",
        "- For local HTTPS, state how the client verifies the run-local certificate.",
    ]


def _test_environment_guidance(
    canonical: bool, language: str | None, *, is_strategy: bool = True,
) -> tuple[str, ...]:
    if not canonical:
        return ("- Do not write a `codd-test-environment` block in this document.",)
    placement = "the Acceptance Criteria section" if is_strategy else "this document"
    lines = [
        f"- Write exactly one `codd-test-environment` fenced YAML block in {placement}:",
        "```codd-test-environment",
        "version: 1",
        "packages: []",
        "assets: []",
        "```",
        "- Use `[]` for either list when nothing is needed.",
    ]
    if can_provision_test_packages(language):
        lines.append(
            "- In `packages`, list every registry package that tests, or the helper processes and servers "
            "they start, import or run, including packages that are also runtime dependencies: the "
            "implementation may not declare them. Write package names only, without versions, paths, or URLs, "
            "so the list cannot conflict with the project's own requirements."
        )
    else:
        lines.append(
            "- Keep `packages` empty. Put test dependencies in the development dependencies "
            "of the project's dependency manifest."
        )
    assets = available_test_assets(language)
    if assets:
        lines.append("- Select `assets` only from this list:")
        for name, spec in assets.items():
            description = " ".join(spec.description.split())
            lines.append(f"  - `{name}` — {description}" if description else f"  - `{name}`")
    else:
        lines.append("- Keep `assets` empty. This language profile lists no assets.")
    return tuple(lines)


def _warn_missing_test_environment(exc: MissingTestEnvironment) -> None:
    print(f"Warning: {exc}", file=sys.stderr)


def _build_test_doc_block(
    capabilities: ProjectCapabilities,
    *,
    node_id: str | None = None,
    output_path: str | None = None,
    project_language: str | None = None,
    within_requirements: bool = False,
) -> list[str]:
    """Build test-document guidance, branched on e2e_modality.

    Unit + integration guidance is universal. The traceability head is
    ROLE-AWARE: the canonical VB doc (``test:test-strategy`` /
    ``docs/test/test_strategy.md``) gets the declaration head; every other test
    doc gets the reference-only head (no first-column ``VB-*`` table). When the
    role is unknown (no ``node_id``/``output_path`` — e.g. single-doc projects
    or legacy callers), default to canonical so a lone test doc still declares
    VBs and back-compat holds. The end-to-end layer adapts:

    * ``browser``  → LANGUAGE-AWARE web E2E. A Python project with an HTTP surface
      and no EXPLICIT browser requirement gets a Python ``pytest`` HTTP E2E
      harness (live server + HTTP client); every other browser project gets
      real browser launch and fixture guidance.
    * ``cli``      → end-to-end tests that invoke the built CLI as a subprocess
      and assert exit codes / stdout / stderr / produced files. No browser, no server.
    * ``device``   → on-device / emulator / hardware-in-the-loop E2E. No web server.
    * ``none``     → integration tests only; no end-to-end UI/browser layer applies.

    The web-E2E harness is resolved DETERMINISTICALLY via
    :func:`codd.e2e_harness.resolve_e2e_harness` (no LLM prose inference). When
    ``project_language`` is ``None`` (unknown / legacy caller), the browser branch
    uses the browser execution conditions.
    """

    modality = capabilities.e2e_modality
    if node_id is None and output_path is None:
        is_canonical = True
    else:
        is_canonical = is_canonical_vb_doc(node_id=node_id, output_path=output_path)
    head = _TEST_DOC_CANONICAL_VB_HEAD if is_canonical else _TEST_DOC_REFERENCE_VB_HEAD
    lines = _within_requirements_vb_head(head) if is_canonical and within_requirements else list(head)
    if is_canonical and within_requirements:
        lines.append(
            "- Exercise each required public invocation by its specified name from this installation. "
            "Observe real startup, processing, "
            "outputs and any required load and elapsed time. For automatic execution, observe the actual trigger "
            "and its effects together. Use an isolated local trigger only where the choice is open. Never substitute "
            "a manual call or simulation, change live schedules or count unavailable evidence as a pass."
        )
        lines.append(
            "- Plan every check to be runnable on any date and at any time. Reach a trigger that follows a clock or "
            "calendar through the timing input its design provides. Prove date and calendar boundaries by giving "
            "chosen moments to the product's own rule, as its design names it, and confirm in the triggered run that "
            "the launch uses that rule. "
            "Wait for a particular real date or time only when a requirement demands that observation. "
            "An operating schedule alone does not."
        )

    harness = resolve_e2e_harness(
        project_language=project_language, capabilities=capabilities
    )

    if modality != "none":
        lines.append("")
        if is_canonical:
            lines.append("- In the verification table, list each applicable end-to-end check as a row.")
        else:
            lines.append(
                "- Under '## 2. Acceptance Criteria', describe the verification evidence applicable to "
                "this document's criteria and reference the corresponding canonical VB ids."
            )

    if modality == "browser" and harness.runner == "pytest_http":
        lines.extend(_python_http_e2e_doc_lines())
        file_layout = (
            _WEB_E2E_DOMAIN_DECOMPOSITION,
            _E2E_OUTPUT_FILE_MAPPING
            + " under `tests/e2e/`, using pytest-convention Python filenames `test_<domain>.py` (NOT `.spec.ts`).",
        )
    elif modality == "browser":
        lines.extend(
            [
                _E2E_COVERAGE_AXES,
                _E2E_DERIVED_COVERAGE,
                _E2E_BOUNDARY_COVERAGE,
                _E2E_COPY_COVERAGE,
                "- E2E tests MUST be split into two distinct levels: API integration tests and browser tests. "
                "Describe endpoint contracts and user interactions separately.",
                REJECTED_INPUTS_RULE,
                "- For web applications with authentication, include evidence for the login-redirect-render "
                "flow from the login page and submission through the post-login URL and its visible content.",
                "",
                _E2E_EXECUTION_CONDITIONS,
                *_WEB_E2E_SERVER_CONDITIONS,
                "- In CI, the server MUST run in the background and pass its health check before tests start.",
                _E2E_DATA_CONDITIONS,
                _E2E_PRECONDITION_SETUP,
                "- Specify `tests/e2e/helpers/` as the shared E2E helper location.",
                "- Browser tests use real browser automation (e.g. Playwright `page`, Cypress `cy`).",
                "- Browser tests require a headed or headless browser. Specify the browser launch configuration "
                "and a separate browser context for each scenario, with cleanup even on failure.",
                "- For local HTTPS, state how HTTP clients verify the run-local certificate and how browser "
                "trust is scoped to that certificate and the loopback origin.",
            ]
        )
        file_layout = (
            _WEB_E2E_DOMAIN_DECOMPOSITION,
            _E2E_OUTPUT_FILE_MAPPING + " under `tests/e2e/`.",
        )
    elif modality == "cli":
        lines.extend(
            [
                "- Describe evidence for declared CLI operations and verifiable behaviors. "
                "Cover positive runs, usage errors, idempotency/re-runs, and boundary inputs. List expected "
                "exit codes, stdout, stderr, and produced files or artifacts for subprocess scenarios. "
                "Usage errors require non-zero exit codes. "
                "For derived outputs, cover the input -> processing -> emitted result chain.",
                "",
                _E2E_EXECUTION_CONDITIONS,
                "- This project has NO browser and NO long-running web server.",
                "- Do NOT use Playwright/Cypress, do NOT launch a browser, and do NOT start a web server.",
                "- Specify the CLI entry point, arguments, and controlled working directory.",
                _E2E_DATA_CONDITIONS,
                _E2E_PRECONDITION_SETUP,
                "- Specify the shared E2E helpers directory for CLI scenarios.",
            ]
        )
        file_layout = (
            "- MECE domain decomposition: Split end-to-end CLI tests into non-overlapping behavioral domains "
            "(one command or coherent command-group per domain file).",
            _E2E_OUTPUT_FILE_MAPPING + ".",
        )
    elif modality == "device":
        lines.extend(
            [
                _E2E_COVERAGE_AXES,
                _E2E_DERIVED_COVERAGE,
                _E2E_BOUNDARY_COVERAGE,
                _E2E_COPY_COVERAGE,
                "- Identify the declared on-device UI, state, sensor or peripheral effects, "
                "and emitted events that each scenario can observe.",
                "",
                _E2E_EXECUTION_CONDITIONS,
                "- End-to-end tests MUST drive the application on an emulator/simulator or real hardware-in-the-loop. "
                "Do NOT assume a browser-on-a-web-server.",
                "- Provisioning: Specify the emulator/simulator or device-farm configuration and any "
                "build/install step required to deploy the app under test before the suite runs.",
                _E2E_DATA_CONDITIONS,
                _E2E_PRECONDITION_SETUP,
                "- Specify the shared E2E helpers directory for on-device scenarios.",
            ]
        )
        file_layout = (
            "- MECE domain decomposition: Split on-device E2E tests into non-overlapping behavioral domains. "
            "Each file owns exactly one domain.",
            _E2E_OUTPUT_FILE_MAPPING + ".",
        )
    else:  # "none"
        lines.extend(
            [
                "",
                "Integration test rules (no end-to-end layer):",
                "- This project has NO user-facing surface and NO end-to-end UI/browser layer; an end-to-end UI/browser test layer does NOT apply. Do NOT generate Playwright/Cypress browser tests, do NOT launch a browser, and do NOT start a web server.",
                "- Provide thorough unit and integration coverage instead: exercise public functions/APIs and module boundaries directly, asserting return values, raised errors, and persisted/observable state.",
                "- Scenario derivation: Derive obligations from design-time `operation_flow` and verifiable behaviors. Cover positive, negative, persistence/readback, boundary, and error-handling cases the design declares.",
                "- Quality gate: Define pass criteria — all PASS, zero SKIP, operation_flow/verifiable-behavior coverage, and any release-blocking constraints from conventions.",
                "- Generation markers: All generated files must include a `@generated-from:` and `@generated-by: codd propagate` header (language-appropriate comment). Manual tests marked `@manual` must be preserved on regeneration.",
            ]
        )
        file_layout = ()

    if is_canonical:
        lines.extend(file_layout)
    return lines


def _build_operations_doc_block(capabilities: ProjectCapabilities) -> list[str]:
    """Build the operations-document meta-prompt guidance, branched on capabilities.

    Server-startup / running-service CI steps are emitted only when
    ``long_running_service`` is true. For non-services, operations are framed as
    release / distribution / packaging plus type-appropriate monitoring. Env-var
    examples use neutral phrasing rather than web-stack-specific names.
    """

    is_service = capabilities.long_running_service
    is_browser_e2e = capabilities.e2e_modality == "browser"

    if is_service:
        pipeline_intro = [
            "",
            "CI/CD Pipeline Generation Meta-Prompt section rules:",
            "- The final section '## CI/CD Pipeline Generation Meta-Prompt' serves as a machine-readable instruction for generating `.github/workflows/ci.yml`.",
            "- Derive CI jobs from the test strategy document: for each test level (unit, integration, E2E, performance), create a corresponding CI job.",
            "- Include build verification: `npm run build` (or equivalent) must pass before tests run.",
            "- Database setup: If the project uses a database, include a service container (e.g. PostgreSQL) with seed step.",
            "- Environment variables: List required project-required secrets/credentials and configuration env vars from the project config and mark which should be GitHub Secrets.",
            "- Merge gate: All test jobs must pass before PR merge is allowed. Specify branch protection rule recommendations.",
            "- Output file: `.github/workflows/ci.yml`. Include `// @generated-by: codd propagate` as a YAML comment.",
            "- Trigger: `on: pull_request` to main/develop branches.",
            "- Caching: Include dependency caching (node_modules, pip cache, etc.) for faster CI runs.",
            "- Failure notification: Recommend but do not require Slack/email notification on failure.",
        ]
    else:
        pipeline_intro = [
            "",
            "CI/CD Pipeline Generation Meta-Prompt section rules:",
            "- The final section '## CI/CD Pipeline Generation Meta-Prompt' serves as a machine-readable instruction for generating `.github/workflows/ci.yml`.",
            "- This project is NOT a long-running service. Frame operations as build → test → release/distribution/packaging, not server deployment. Do NOT generate server-startup, health-check, or running-service steps.",
            "- Derive CI jobs from the test strategy document: for each test level (unit, integration, etc.), create a corresponding CI job.",
            "- Include build verification: the project's build/packaging command must pass before tests run.",
            "- Release/distribution: include a release job appropriate to the artifact type (e.g. publish a package/binary/library to its registry or attach build artifacts to a release) rather than deploying a server.",
            "- Environment variables: List the project-required secrets/credentials and configuration env vars from the project config, and mark which should be GitHub Secrets.",
            "- Merge gate: All test jobs must pass before PR merge is allowed. Specify branch protection rule recommendations.",
            "- Output file: `.github/workflows/ci.yml`. Include `# @generated-by: codd propagate` as a YAML comment.",
            "- Trigger: `on: pull_request` to main/develop branches.",
            "- Caching: Include dependency caching (node_modules, pip cache, etc.) for faster CI runs.",
            "- Monitoring: frame monitoring around release health / error reporting / usage telemetry appropriate to the artifact, not server uptime checks.",
            "- Failure notification: Recommend but do not require Slack/email notification on failure.",
        ]

    common_tail = [
        "",
        "Prerequisite Validation rules:",
        "- Before referencing any tool or package in a CI step (e.g., a linter, test runner, build tool), verify it exists in the project's dependency manifest (package.json, requirements.txt, pyproject.toml, etc.).",
        "- If a required tool is missing, either add an install step in CI or note it as a prerequisite that must be added to the project's dev dependencies.",
        "- Do not generate CI steps that invoke tools the project has not installed.",
        "",
        "Runtime Compatibility rules:",
        "- When generating configuration files or CI steps, detect the project's existing tool versions (framework, linter, test runner) and produce version-compatible output.",
        "- Avoid generating config formats or flags that require a newer version than what the project uses (e.g., flat config for ESLint <9, or module syntax for older Node.js).",
        "- If version information is available in package.json, requirements.txt, or lock files, use it to guide config format choices.",
    ]

    lines = pipeline_intro + common_tail

    if is_service and is_browser_e2e:
        lines.extend(
            [
                "",
                "E2E Job Server Startup rules:",
                "- If the CI includes E2E tests for a web application, the E2E job MUST include steps to build and start the application server before running tests.",
                "- Detect the project type (web app, CLI, library) from the project structure and only add server startup for web applications.",
                "- Include a readiness check (e.g., wait-on, curl health endpoint) between server start and test execution to avoid race conditions.",
            ]
        )

    return lines
MARKDOWN_FENCE_RE = re.compile(r"^\s*```(?:markdown|md)?\s*\n(?P<body>.*)\n```\s*$", re.IGNORECASE | re.DOTALL)
FENCE_LINE_RE = re.compile(r"^\s*```(?:[a-zA-Z0-9_-]+)?\s*$")
TITLE_HEADING_RE = re.compile(r"^\s*#\s+(?P<title>.+?)\s*$")
SECTION_HEADING_RE = re.compile(r"^##\s+.+$", re.MULTILINE)
MERMAID_FENCE_RE = re.compile(r"```mermaid\b", re.IGNORECASE)
H1_HEADING_RE = re.compile(r"^#\s+(.+)$")
H3_HEADING_RE = re.compile(r"^###\s+(.+)$")
BOLD_HEADING_RE = re.compile(r"^\*\*(\d+\.\s+.+?)\*\*\s*$")
META_PREAMBLE_PATTERNS = (
    re.compile(r"^\s*the\s+docs?(?:/[a-z0-9._-]+)*\s+directory\b.*$", re.IGNORECASE),
    re.compile(r"^\s*the\s+dependency\s+documents\s+provided\s+inline\b.*$", re.IGNORECASE),
    re.compile(r"^\s*the\s+existing\s+(?:file|document|content)\b.*$", re.IGNORECASE),
    re.compile(r"^\s*now\s+i\s+have\s+enough\s+context\b.*$", re.IGNORECASE),
    re.compile(r"^\s*no\s+existing\s+file\s+found\b.*$", re.IGNORECASE),
    re.compile(r"^\s*since the user\b.*$", re.IGNORECASE),
    re.compile(r"^\s*i\s+need\s+to\s+write\s+just\s+the\s+document\s+body\b.*$", re.IGNORECASE),
    re.compile(
        r"^\s*.*\b(?:i(?:'|’)ll\s+(?:now\s+)?(?:output|write|create)|let me(?:\s+now)?\s+write)\b.*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*let me(?:\s+(?:review|verify|check|compare))\b.*$", re.IGNORECASE),
    re.compile(
        r"^\s*(?:here is|here(?:'|’)s)\b.*\b(?:document|markdown|body|content)\b.*$",
        re.IGNORECASE,
    ),
    re.compile(r"^\s*[-*]\s+.+→\s+covered\b.*$", re.IGNORECASE),
    re.compile(r"^\s*`[^`]+`\s+を(?:作成|生成)しました。?\s*$"),
    re.compile(r"^\s*(?:主要|主な)な?構成[:：]\s*$"),
    re.compile(r"^\s*(?:以下|上記)の(?:内容|構成|設計)で(?:作成|生成)しました。?\s*$"),
)


@dataclass(frozen=True)
class WaveArtifact:
    """Normalized wave_config entry."""

    wave: int
    node_id: str
    output: str
    title: str
    depends_on: list[dict[str, Any]]
    conventions: list[dict[str, Any]]
    modules: list[str] = ()
    behavior_owners: tuple[str, ...] | None = None
    owns_operation_flow: bool | None = None
    required_artifact_id: str | None = None
    required_artifact_scope: dict[str, str] | None = None
    owns_actor_facing: bool | None = None


@dataclass(frozen=True)
class GenerationResult:
    """Result of rendering one artifact."""

    node_id: str
    path: Path
    status: str


@dataclass(frozen=True)
class DependencyDocument:
    """Resolved dependency document used as AI context."""

    node_id: str
    path: Path
    content: str


def _reconciliation_audit_excerpt(text: str) -> dict[str, Any]:
    limit = 64 * 1024
    length = len(text)
    if length > limit:
        marker = "\n[excerpt truncated]\n"
        keep = (limit - len(marker)) // 2
        text = text[:keep] + marker + text[-keep:]
    return {"text": text, "original_chars": length, "truncated": length > limit}


class _ReconciliationScopeError(ValueError):
    def __init__(self, message: str, operation: str, original_line: int, proposal_line: int) -> None:
        super().__init__(message)
        self.operation = operation
        self.original_line = original_line
        self.proposal_line = proposal_line

    def audit_excerpt(self, original: list[str], proposal: list[str]) -> dict[str, Any]:
        focus = 0
        if self.operation == "replacement":
            before = original[self.original_line - 1]
            after = proposal[self.proposal_line - 1]
            focus = next((i for i, (left, right) in enumerate(zip(before, after)) if left != right),
                         min(len(before), len(after)))

        def excerpt(lines: list[str], position: int, *, gap: bool) -> dict[str, Any]:
            number = min(max(1, position), len(lines))
            line = lines[number - 1] if number else ""
            limit = 512
            start = max(0, min(focus - limit // 2, len(line) - limit))
            details = {
                "line": number or None, "start_char": start + 1, "text": line[start:start + limit],
                "original_chars": len(line), "truncated": len(line) > limit,
            }
            if gap:
                details["after_line"] = position
            return details

        return {
            "operation": self.operation,
            "original": excerpt(original, self.original_line, gap=self.operation == "insertion"),
            "proposal": excerpt(proposal, self.proposal_line, gap=self.operation == "deletion"),
        }


_VERIFICATION_CONDITION_GUIDANCE = (
    "Base each mandatory verification condition only on a stated requirement, a recorded decision "
    "(provisional or human-confirmed, including provisional decisions stated in this document's body), "
    "or a design document this document depends on, and keep incidental setup choices such as how test data "
    "is created out of the pass criteria.\n"
    "Cover every behavior defined by those sources, including boundary cases, using the smallest sufficient "
    "evidence under the stated conditions and applying the existing scope, coverage, and boundary guidance "
    "within those conditions."
)

_NO_VERIFICATION_CONDITIONS_GUIDANCE = (
    "Do not write verification conditions or test viewpoints in this document because they belong "
    "in the test strategy's verifiable-behavior table."
)


_RECONCILIATION_GUIDANCE = (
    "Earlier designs are authoritative, including what they leave undefined.\n"
    "Replace behavior that needs missing support with the simplest behavior using only what earlier designs provide.\n"
    "State provisional decisions in the body when requirements leave a choice open, and align boundary cases.\n"
    "Clear resolved disagreements and do not report the same missing support again.\n"
    "Keep missing support in unresolved only when an explicit requirement needs it.\n"
    "Preserve that requirement and cite its source and relevant text in the body passage marked by the unresolved anchor.\n"
)


_OWNED_OPERATION_GUIDANCE = (
    "Where you own how to perform an upstream operation, give its minimum executable form once, including "
    "direct invocation, input or selection, authorization and denial, transitions and outputs as applicable. "
    "Decide details left to this owner without adding requirements. Respect explicit constraints and deliberate "
    "omissions. Cite other owners. "
    "Never invent upstream support or defer essential design choices to implementation or tests. "
    "Keep specified environments, external triggers, inputs, load and timing. Where setup is open, choose what "
    "this run can prepare in isolation for real execution, including required automatic triggers. A schedule or "
    "procedure alone does not imply an existing deployment, credentials, resident service or specific tool. "
    "When the automatic trigger you provide follows a clock or calendar, keep its specified time as the default "
    "and let the same launch take that timing as input, so that an isolated run started at any moment reaches the "
    "real trigger within minutes through the same decision, launch, arguments and completion. Where that launch "
    "derives a date or period from the current moment, name the rule that does so and let it take that moment as "
    "input. These inputs make the operation executable and are not added features. Omit them only where an explicit "
    "constraint forbids them."
)


def _verification_guidance(omit_verification_conditions: bool, doc_type: str) -> str:
    if not omit_verification_conditions:
        return _VERIFICATION_CONDITION_GUIDANCE
    guidance = _NO_VERIFICATION_CONDITIONS_GUIDANCE
    # Infrastructure owners use the generic document template.
    if doc_type in {"document", "operations"}:
        guidance += (
            "\nApply all conventions and retain the design rules, boundaries, outcomes, completion conditions, "
            "operational steps and release decisions owned here, including when to stop or recover, while referring "
            "to the test strategy for test procedures and their pass criteria without repeating them or inventing IDs."
        )
    return guidance


def _reconciliation_body(body: str) -> tuple[str, str, str, list[str]]:
    start = len(body) - len(body.lstrip("\r\n"))
    end = max(start, len(body.rstrip("\r\n")))
    source = body[start:end]
    lines = source.splitlines()
    # The first trailing separator belongs to the last numbered line.
    # Later separators are the document's trailing blank lines.
    if lines and lines[-1] and source.endswith(lines[-1]) and end < len(body):
        end += 2 if body.startswith("\r\n", end) else 1
        source = body[start:end]
    return body[:start], source, body[end:], lines


def _number_reconciliation_lines(lines: list[str]) -> str:
    return "\n".join(f"{number}: {line}" for number, line in enumerate(lines, 1))


def _reconciliation_body_lines(body: str) -> list[str]:
    """Blank declarations in the anchor-free body without shifting the approved line numbers."""
    _, source, _, _ = _reconciliation_body(body)
    lines = source.splitlines(keepends=True)
    for first, last in _contract_blocks(source):
        lines[first:last + 1] = [""] * (last + 1 - first)
    return lines


def _parse_reconciliation_scope(data: Any, line_count: int) -> tuple[set[int], set[int]]:
    if not isinstance(data, dict) or data.keys() != {"replace_lines", "insert_after"}:
        raise ValueError("expected replace_lines and insert_after")
    for key, minimum in (("replace_lines", 1), ("insert_after", 0)):
        if not isinstance(data[key], list) or any(
            type(i) is not int or not minimum <= i <= line_count for i in data[key]
        ):
            raise ValueError(f"invalid line numbers in {key}")
    if not any(data.values()):
        raise ValueError("no edit locations selected")
    return set(data["replace_lines"]), set(data["insert_after"])


def _select_same_wave_scopes(
    artifacts: tuple[WaveArtifact, ...], rewrites: dict[str, _DesignRewrite],
    evidence: str, ai_command: str, feedback: str, project_root: Path,
) -> dict[str, _DesignRewrite]:
    from codd.llm.plan_deriver import strip_json_fence

    line_counts: dict[str, int] = {}
    originals = []
    for artifact in artifacts:
        output = artifact.output
        before = rewrites[output].before
        original = parse_frontmatter(before, yaml_loader=StrictDesignLoader)
        _, _, _, lines = _reconciliation_body(original.body)
        line_counts[output] = len(lines)
        contract = parse_behavior_contract(before, output)
        assert contract is not None
        assignments = [f"Owned specifications: {list(contract.owns)}"]
        if artifact.owns_operation_flow:
            assignments.append("This document owns the operation_flow.")
        if artifact.owns_actor_facing:
            assignments.append("This document owns the actor-facing surface and copy.")
        ownership = "\n".join([*assignments, *_required_artifact_scope_guidance(artifact)])
        frontmatter = _reconciliation_frontmatter(before, original.body)
        originals.append(f"{output}:\n{ownership}\n{frontmatter}Original body:\n{_number_reconciliation_lines(lines)}")
    validation = f"Latest validation:\n{feedback}\n\n" if feedback else ""
    response = _invoke_ai_command(ai_command, (
        "Select reconciliation edit locations for the reported disagreement between these documents.\n\n"
        f"{with_requirement_appendix(evidence, project_root)}\n\n"
        "Use the requirements and common upstream designs as authority. Use the two drafts and their assigned "
        "responsibilities to locate the affected decisions. The order of the drafts and the order of the report "
        "give neither draft authority over the other. Keep each decision in its owning document.\n"
        "Select only the affected lines, including any affected anchors and behavior declarations. Select one "
        "or both drafts as needed and omit any draft that needs no change. Lines are numbered from 1; use 0 in "
        "insert_after for an insertion before line 1.\n"
        'Return JSON with exactly two fields: "edits" maps each selected output path to integer lists '
        '"replace_lines" and "insert_after". If these sources leave the answer open, state one consistent '
        'answer in "provisional_decision" for all selected drafts. Otherwise use an empty string.\n\n'
        f"{validation}" + "\n\n".join(originals)
    ))
    excerpt = _reconciliation_audit_excerpt(response)
    for rewrite in rewrites.values():
        rewrite.scope_response = excerpt
    try:
        data = json.loads(strip_json_fence(response))
        if (not isinstance(data, dict) or data.keys() != {"edits", "provisional_decision"}
                or not isinstance(data["edits"], dict) or not isinstance(data["provisional_decision"], str)):
            raise ValueError("expected edits and a provisional_decision string")
        edits = data["edits"]
        if not edits:
            raise ValueError("no documents selected")
        if edits.keys() - line_counts.keys():
            raise ValueError("edit locations must name only the reported documents")
        scopes = {output: _parse_reconciliation_scope(scope, line_counts[output]) for output, scope in edits.items()}
    except ValueError as exc:
        raise ValueError(f"invalid reconciliation edit scope: {exc}") from exc

    guidance = (
        "Only the requirements and common upstream designs settle this reported disagreement. "
        "Keep decisions in their owning documents and refer to the owner's section in prose for decisions "
        "outside your responsibility. Use case_ref only for available owner cases reachable through the plan. "
        "Preserve unrelated decisions and declarations, and clear only reports you have resolved."
    )
    if decision := data["provisional_decision"]:
        guidance += (
            "\nApply this provisional decision within your assigned scope and state it in the body "
            f"where your document owns the decision:\n{decision}"
        )
    return {
        output: replace(rewrites[output], scope=scope, same_wave_context=guidance)
        for output, scope in scopes.items()
    }


def _reconciliation_frontmatter(before: str, body: str) -> str:
    frontmatter = before.removesuffix(body)
    return f"Original frontmatter (reference only):\n{frontmatter.rstrip()}\n\n" if frontmatter else ""


@dataclass
class _DesignRewrite:
    before: str
    reasons: str
    scope: tuple[set[int], set[int]] | None = None
    selecting_scope: bool = False
    scope_response: dict[str, Any] | None = None
    proposal: dict[str, Any] | None = None
    requirements: tuple[DependencyDocument, ...] = ()
    same_wave_context: str = ""
    reports: tuple[tuple[DesignDisagreement, _DesignRewrite], ...] = ()
    edits: list[tuple[int, int, int, int]] | None = None

    def audit_scope(self) -> dict[str, Any]:
        scope = None
        if self.scope is not None:
            replace_lines, insert_after = self.scope
            scope = {"replace_lines": sorted(replace_lines), "insert_after": sorted(insert_after)}
        return {"scope": scope, "scope_response": self.scope_response}

    def audit_reports(self) -> list[dict[str, Any]]:
        return [asdict(issue) | selection.audit_scope() for issue, selection in self.reports]

    def audit_details(self) -> dict[str, Any]:
        source = self.reports[0][1] if len(self.reports) == 1 else self
        details = source.audit_scope() | {"proposal": self.proposal}
        if len(self.reports) > 1:
            details["reports"] = self.audit_reports()
        return details

    def draft(
        self, artifact: WaveArtifact, dependencies: list[DependencyDocument],
        ai_command: str, feedback: str | None, project_root: Path, *,
        test_environment_guidance: tuple[str, ...] = (),
        omit_verification_conditions: bool = False,
    ) -> str:
        proposed = self.propose(
            artifact, dependencies, ai_command, feedback, project_root,
            test_environment_guidance=test_environment_guidance,
            omit_verification_conditions=omit_verification_conditions,
        )
        return proposed()

    def propose(
        self, artifact: WaveArtifact, dependencies: list[DependencyDocument],
        ai_command: str, feedback: str | None, project_root: Path, *,
        test_environment_guidance: tuple[str, ...] = (),
        omit_verification_conditions: bool = False,
    ) -> Callable[[], str]:
        """Get the full proposal now. Apply it once all the original drafts have been read."""
        original = parse_frontmatter(self.before, yaml_loader=StrictDesignLoader)
        leading, source, suffix, lines = _reconciliation_body(original.body)
        prefix = self.before.removesuffix(original.body) + leading
        numbered = _number_reconciliation_lines(lines)

        context = "\n\n".join(
            f"{doc.path}:\n{design_reader_text(doc.content, preserve_behavior_anchors=True)}"
            for doc in dependencies
        )
        dependency_paths = {doc.path for doc in dependencies}
        requirements = "\n\n".join(
            f"{doc.path}:\n{doc.content}" for doc in self.requirements if doc.path not in dependency_paths
        )
        if requirements:
            context += f"\n\nRequirement documents:\n{requirements}"
        context = with_requirement_appendix(context, project_root)
        verification = _verification_guidance(omit_verification_conditions, _infer_doc_type(artifact.output))
        if is_behavior_owner_document(artifact.output):
            verification += "\n" + _OWNED_OPERATION_GUIDANCE
        guidance = _RECONCILIATION_GUIDANCE + verification
        # Select each earlier-wave issue separately when it overlaps a pair.
        # Only the request for the full proposal uses the union of the scopes.
        selections = [selection for _, selection in self.reports] or [self]
        for selection in selections:
            if selection.scope is None:
                self.selecting_scope = True
                selection.scope_response = None
                selection.scope = selection._select_scope(
                    artifact, lines, len(prefix.splitlines()), numbered, context, ai_command,
                    guidance=guidance,
                )
                self.selecting_scope = False
        if len(selections) > 1:
            self.scope = (set(), set())
            for selection in selections:
                assert selection.scope is not None
                self.scope[0].update(selection.scope[0])
                self.scope[1].update(selection.scope[1])
            self.edits = []
        else:
            self.scope = selections[0].scope
        scope = self.scope
        assert scope is not None
        replace_lines, insert_after = scope
        ownership_scope = "\n".join(_required_artifact_scope_guidance(artifact))
        if ownership_scope:
            ownership_scope += "\n\n"
        environment_rules = "\n".join(test_environment_guidance)
        if environment_rules:
            environment_rules += "\n"
        report = f"Reported disagreements:\n{self.reasons}\n\n" if self.reasons else ""
        reference_heading = "Fixed dependency documents"
        frontmatter = ""
        if self.same_wave_context:
            reference_heading = "Reference documents"
            guidance = f"{self.same_wave_context}\n\n{verification}"
            frontmatter = _reconciliation_frontmatter(self.before, original.body)
        prompt = _inject_lexicon(
            f"Reconcile the Markdown document at {artifact.output}.\nNode ID: {artifact.node_id}\n"
            f"{report}{reference_heading}:\n{context}\n\n"
            f"{feedback or ''}\n\n{CONTRACT_GUIDANCE}\n\n"
            f"{guidance}\n\n"
            "Return the full Markdown body, preserving every line outside the approved edit scope verbatim. "
            "Within the approved lines, retain clauses unrelated to the disagreement. "
            "Keep the existing ownership and any declaration unrelated to these disagreements. "
            "No frontmatter, line numbers, outer code fence, or commentary.\n"
            f"Lines allowed to be replaced or removed: {sorted(replace_lines)}\n"
            f"New lines may be inserted after these lines only (0 means before line 1): {sorted(insert_after)}\n\n"
            f"{ownership_scope}"
            f"{environment_rules}"
            f"{frontmatter}"
            f"Original body (numbered for reference):\n{numbered}",
            project_root,
        )
        response = _invoke_ai_command(ai_command, prompt)
        proposal = response.strip("\r\n").splitlines()
        self.proposal = _reconciliation_audit_excerpt(response)
        if self.proposal["truncated"]:
            change = "\n".join(unified_diff(lines, proposal, n=1, lineterm=""))
            self.proposal["change"] = _reconciliation_audit_excerpt(change)

        def apply() -> str:
            try:
                updated = _apply_reconciliation_scope(
                    artifact.output, source, proposal, scope, suffix=suffix, edits=self.edits,
                )
            except _ReconciliationScopeError as exc:
                if self.proposal["truncated"]:
                    self.proposal["violation"] = exc.audit_excerpt(lines, proposal)
                raise
            _validate_generated_body(artifact.title, updated, output_path=artifact.output)
            if original.error:
                return prefix + updated
            if design_operation_flow(original) is not None:
                rendered = prefix + updated
                validate_operation_flow_update(original, rendered, artifact.output)
                return rendered
            metadata = original.mapping if original.has_block else {"codd": {}}
            codd_meta = codd_block(metadata, fallback_top_level=True)
            assert codd_meta is not None
            if _lift_operation_flow(codd_meta, updated, previous_body=original.body):
                return render_frontmatter(metadata) + leading + updated
            return prefix + updated

        return apply

    def _select_scope(
        self, artifact: WaveArtifact, lines: list[str], line_offset: int, numbered: str, context: str, ai_command: str,
        *, guidance: str,
    ) -> tuple[set[int], set[int]]:
        # When the whole document makes just one declared claim in one prose
        # line, that line and its declaration already locate the only decision.
        [(first, last)] = _contract_blocks("\n".join(lines))
        contract = parse_behavior_contract(self.before, artifact.output)
        assert contract is not None
        prose = [i for i, line in enumerate(lines, 1)
                 if not first < i <= last + 1 and line.strip() and not line.lstrip().startswith("#")]
        if (len(prose) == 1 and list(contract.owns.values()) == [f"{artifact.output}:{line_offset + prose[0]}"]
                and not contract.cases and not contract.unresolved):
            interior = set(range(first + 2, last + 1))
            return set(prose) | interior, interior | {first + 1}

        # Freeze the scope before asking for replacement text. A rejected
        # rewrite must not be able to widen its own scope on the next attempt.
        response = _invoke_ai_command(ai_command, (
            f"Select reconciliation edit locations in {artifact.output}.\n"
            f"Reported disagreements:\n{self.reasons}\n\nFixed dependency documents:\n{context}\n\n"
            f"{guidance}\n\n"
            "Select only the individual lines that must change or be removed to resolve these disagreements, "
            "including affected table rows, anchors and codd-behavior declarations. Also select positions for any "
            "necessary new lines, such as the provisional decision and boundary declarations. Preserve all "
            "other decisions, wording, formatting and declarations. Return a JSON object with exactly the "
            "integer lists replace_lines and insert_after. Numbering starts at 1; use 0 in insert_after to "
            "allow insertion before line 1. Return locations only.\n\n"
            f"Original body:\n{numbered}"
        ))
        self.scope_response = _reconciliation_audit_excerpt(response)
        try:
            from codd.llm.plan_deriver import strip_json_fence

            return _parse_reconciliation_scope(json.loads(strip_json_fence(response)), len(lines))
        except ValueError as exc:
            raise ValueError(f"{artifact.output}: invalid reconciliation edit scope: {exc}") from exc


def _apply_reconciliation_scope(
    output: str, source: str, new: list[str], scope: tuple[set[int], set[int]], *, suffix: str = "",
    edits: list[tuple[int, int, int, int]] | None = None,
) -> str:
    """Apply the approved line edits to the snapshot, preserving untouched bytes."""
    replace_lines, insert_after = scope
    old = source.splitlines()
    old_count, new_count = len(old), len(new)
    required = [0] * (old_count + 1)
    for number in range(old_count, 0, -1):
        required[number - 1] = required[number] + (number not in replace_lines)
    # A state counts consumed original and proposal lines. An insertion stays
    # at the same original gap, while a deletion emits zero proposal lines.
    pending = [(0, 0, (0, 0))]
    costs = {(0, 0): (0, 0)}
    parents: dict[tuple[int, int], tuple[int, int] | None] = {(0, 0): None}
    goal = (old_count, new_count)
    progress = (0, 0, 0)
    while pending:
        unmatched, changes, current = pending.pop() if edits is None else heapq.heappop(pending)
        if edits is not None and costs[current] != (unmatched, changes):
            continue
        if current == goal:
            break
        i, j = current
        # Within equally long original prefixes, avoid consuming potential
        # matches for the remaining protected lines at a legal insertion gap.
        shortage = max(0, required[i] - (new_count - j))
        progress = max(progress, (i, -shortage, j))
        editable = i + 1 in replace_lines
        candidates = []
        if i < old_count and editable:
            candidates.append(((i + 1, j), 1))
        if j < new_count and i in insert_after:
            candidates.append(((i, j + 1), 1))
        if i < old_count and j < new_count and (editable or old[i] == new[j]):
            candidates.append(((i + 1, j + 1), 0 if old[i] == new[j] else 2))
        for candidate, skipped in candidates:
            if edits is None:
                # Keep the original first legal alignment for a single scope.
                if candidate in parents:
                    continue
                pending.append((0, 0, candidate))
            else:
                # With multiple reports, minimize unmatched lines on both sides
                # (old + new - 2 * matches), then prefer one replacement over a
                # deletion and insertion. A shift alone must not count as edits.
                cost = unmatched + skipped, changes + (skipped != 0)
                if candidate in costs and costs[candidate] <= cost:
                    continue
                costs[candidate] = cost
                heapq.heappush(pending, (*cost, candidate))
            parents[candidate] = current
    else:
        i, _, j = progress
        raise _reconciliation_scope_error(output, old[i:], new[j:], scope, original_offset=i, proposal_offset=j)

    # Trace the accepted path back to learn which original line, if any,
    # supplied each proposal line. Reuse that line's original separator.
    original_indices = []
    while (previous := parents[current]) is not None:
        i, j = current
        original, proposed = previous
        if edits is not None and (i == original or j == proposed or old[original] != new[proposed]):
            # Keep the accepted slices in reverse order so each report's edits
            # can be applied independently without renumbering subsequent lines.
            edits.append((original, i, proposed, j))
        if j != proposed:
            original_indices.append(original if i != original else None)
        current = previous
    endings = [raw[len(line):] for raw, line in zip(source.splitlines(keepends=True), old)]
    newline = next((ending for ending in endings if ending), "\n")
    pieces = []
    for j, (line, original) in enumerate(zip(new, reversed(original_indices))):
        ending = endings[original] if original is not None else ""
        if not ending:
            if j + 1 < new_count or not line:
                ending = newline
            elif original is None and endings:
                ending = endings[-1]
        pieces.append((line + ending, original is None or original + 1 in replace_lines))

    pieces.append((suffix, False))
    updated = []
    previous_editable = False
    for piece, editable in pieces:
        # Prevent a standalone CR and a blank line's LF from merging. Adjust
        # an editable side first. For two protected lines, add a CR at the
        # edit boundary while retaining both original byte sequences.
        if piece.startswith("\n") and updated and updated[-1].endswith("\r"):
            if previous_editable:
                updated[-1] += "\n"
            else:
                piece = "\r" + piece
        updated.append(piece)
        previous_editable = editable
    return "".join(updated)


def _reconciliation_scope_error(
    output: str, old: list[str], new: list[str], scope: tuple[set[int], set[int]],
    *, original_offset: int, proposal_offset: int,
) -> _ReconciliationScopeError:
    # Diagnose the remaining suffix after the furthest approved prefix. A
    # full-document diff could report an earlier, already admissible edit.
    replace_lines, insert_after = scope
    violations: list[tuple[str, str, int, int]] = []
    for tag, start, end, new_start, new_end in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        start += original_offset
        end += original_offset
        new_start += proposal_offset
        new_end += proposal_offset
        for number in range(start + 1, end + 1):
            if number not in replace_lines:
                proposed = new_start + number - start
                if proposed <= new_end:
                    violations.append((f"replacement at line {number}", "replacement", number, proposed))
                else:
                    violations.append((f"deletion at line {number}", "deletion", number, new_end))
                break
        if new_end - new_start > end - start and not any(i in insert_after for i in range(start, end + 1)):
            location = f"after line {end}" if end else "before line 1 (position 0)"
            violations.append((f"insertion {location}", "insertion", end, new_start + end - start + 1))
        if violations:
            break
    descriptions = " and ".join(violation[0] for violation in violations)
    _, operation, original_line, proposal_line = violations[0]
    return _ReconciliationScopeError(
        f"{output}: rewrite proposes {descriptions} outside the approved edit scope. "
        f"Keep all other lines unchanged and use only replace_lines={sorted(replace_lines)} "
        f"and insert_after={sorted(insert_after)}.",
        operation, original_line, proposal_line,
    )


def generate_wave(
    project_root: Path,
    wave: int,
    force: bool = False,
    ai_command: str | None = None,
    feedback: str | None = None,
    *,
    environment_language: str | None = None,
) -> list[GenerationResult]:
    """Generate or skip all documents configured for a wave."""
    config = _load_project_config(project_root)
    artifacts = _load_wave_artifacts(config)
    selected = [artifact for artifact in artifacts if artifact.wave == wave]
    if not selected:
        raise ValueError(f"wave_config has no entries for wave {wave}")

    generate_artifact = _artifact_generator(
        project_root, config, artifacts, ai_command, environment_language=environment_language,
    )

    results: list[GenerationResult] = []
    for artifact in selected:
        output_path = project_root / artifact.output
        if output_path.exists() and not force:
            results.append(GenerationResult(node_id=artifact.node_id, path=output_path, status="skipped"))
            continue
        rejected: dict[str, str] = {}
        try:
            result = generate_artifact(artifact=artifact, feedback=feedback, rejected=rejected)
        except DesignConsistencyError as exc:
            result = _reconcile_upstream_design(
                project_root, config, artifacts, generate_artifact, exc,
                ai_command=ai_command, feedback=feedback, rejected=rejected,
            )
            if result is None:
                raise
        results.append(result)

    _enforce_vb_declaration_coherence(project_root, config, results)
    return results


def _artifact_generator(
    project_root: Path, config: dict[str, Any], artifacts: list[WaveArtifact], ai_command: str | None,
    *, environment_language: str | None = None,
) -> Callable[..., GenerationResult]:
    from codd.scanner import build_document_node_path_map

    environment_roles, _ = resolve_test_environment_documents(
        project_root, config, pending_outputs=(artifact.output for artifact in artifacts),
    )

    resolved_ai_command = _resolve_ai_command(config, ai_command, command_name="generate")
    return partial(
        _generate_one_artifact,
        project_root=project_root,
        config=config,
        global_conventions=_normalize_conventions(config.get("conventions", [])),
        depended_by_map=_build_depended_by_map(artifacts),
        document_node_paths=build_document_node_path_map(project_root, config),
        resolved_ai_command=resolved_ai_command,
        body_max_retries=_body_max_retries(config),
        capabilities=_resolve_generation_capabilities(config, project_root),
        project_language=_resolve_project_language(config),
        layout_placement=_resolve_layout_placement_contract(config, project_root),
        environment_roles=environment_roles,
        environment_language=environment_language,
    )


_PendingRewrite = tuple[Callable[[], str], Callable[[str, dict[str, str | None]], None]]


def _generate_one_artifact(
    *,
    artifact: WaveArtifact,
    project_root: Path,
    config: dict[str, Any],
    global_conventions: list[dict[str, Any]],
    depended_by_map: dict[str, list[dict[str, Any]]],
    document_node_paths: dict[str, Path],
    resolved_ai_command: str,
    body_max_retries: int,
    capabilities: "ProjectCapabilities | None",
    project_language: str | None,
    environment_roles: dict[Path, EnvironmentDocumentRole],
    environment_language: str | None,
    layout_placement: str = "",
    feedback: str | None,
    vb_registry_repair: bool = False,
    drafts: dict[str, str | None] | None = None,
    context: tuple[WaveArtifact, ...] = (),
    rewrite: _DesignRewrite | None = None,
    rejected: dict[str, str] | None = None,
    pending_rewrites: dict[str, _PendingRewrite] | None = None,
    require_consistency: bool = False,
) -> GenerationResult:
    """Render ONE artifact's document and write it.

    The shared per-artifact rendering step used by both :func:`generate_wave`
    (the wave loop) and :func:`regenerate_artifact` (the single-doc repair seam).
    The wave loop handles skip-if-exists. The managed requirements appendix is
    reserved for elicit and human editing.
    """

    managed = is_managed_behavior_document(
        config, artifact.output,
        planned=artifact.behavior_owners is not None or artifact.owns_operation_flow is not None,
        project_root=project_root,
    )
    check_emitted_contract = (
        not managed and not design_consistency_disabled(config)
        and is_behavior_document(artifact.output) and has_planned_behavior_owners(config)
    )
    output_path = project_root / artifact.output
    if managed:
        output_path = resolve_project_path(project_root, artifact.output)
        if output_path is None:
            raise ValueError(f"{artifact.output}: design output escapes the project")
    operation_flow_owner_elsewhere = (
        managed and artifact.owns_operation_flow is False
        and has_other_operation_flow_owner(config, artifact.output)
    )
    omit_verification_conditions = _omit_verification_conditions(project_root, config, artifact.output)
    # Cited peers use their planned paths even if a pre-existing file shadows
    # their node id. Additional context does not change the rendered dependencies.
    dependency_drafts = drafts
    if require_consistency and drafts:
        # Path(peer.output) normalizes "." and repeated separators. Keep the
        # original plan keys for consistency checks, publishing and the audit.
        dependency_drafts = {Path(output).as_posix(): text for output, text in drafts.items()}
    dependency_documents = _load_dependency_documents(
        project_root, artifact.depends_on + [{"id": peer.node_id} for peer in context],
        document_node_paths | {peer.node_id: Path(peer.output) for peer in context}, drafts=dependency_drafts,
    )
    include_dod_guidance = True
    if is_canonical_vb_doc(artifact.node_id, artifact.output):
        obligations = _design_dod_ids(project_root, config)
        include_dod_guidance = bool(obligations)
        if vb_registry_repair and feedback and obligations:
            # Regeneration replaces the entire registry. Supply definitions for
            # owners absent from its actual inputs without changing dependencies.
            supplied = {document.path for document in dependency_documents}
            extra: dict[str, dict[str, Any]] = {}
            for key, (owner, definition) in obligations.items():
                if Path(owner) not in supplied:
                    extra.setdefault(owner, {})[key] = definition
            if extra:
                feedback += "\n\nDesign obligation definitions by owner:\n" + yaml.safe_dump(
                    extra, allow_unicode=True, sort_keys=False,
                )
    environment_guidance: tuple[str, ...] = ()
    root = project_root.resolve()
    # Wave outputs are written verbatim. Verification strips whitespace from
    # the wave's test-document paths, so those spellings must not be conflated.
    target = resolve_project_path(root, artifact.output) if artifact.output == artifact.output.strip() else None
    role = environment_roles.get(target) if target is not None else None
    canonical_environment = role is EnvironmentDocumentRole.CANONICAL
    if canonical_environment:
        from codd.greenfield.pipeline import resolve_verify_language

        environment_language = resolve_verify_language(config, language=environment_language, project_root=root)
    if role is not None:
        environment_guidance = _test_environment_guidance(
            canonical_environment, environment_language,
            is_strategy=(
                _infer_doc_type(artifact.output) == "test"
                and is_canonical_vb_doc(node_id=artifact.node_id, output_path=artifact.output)
            ),
        )

    def check_environment(text: str) -> None:
        if target is not None and role is not None:
            declaration = parse_generated_test_environment(target.relative_to(root), text, role=role)
            if declaration is not None:
                validate_declared_test_environment(declaration, environment_language)

    def reference_feedback() -> str:
        if not (managed or check_emitted_contract):
            return ""
        catalog = _behavior_case_catalog(
            project_root, artifact, _load_wave_artifacts(config, include_behavior_ownership=True), drafts=drafts,
        )
        references = [case["case_ref"] for peer in catalog for case in peer["cases"] if "case_ref" in case]
        return f"Available owner case_ref values: {references}."

    if rewrite is not None:
        assert drafts is not None
        propose = rewrite.propose(
            artifact, dependency_documents, resolved_ai_command,
            "\n".join(filter(None, [feedback, reference_feedback()])), project_root,
            test_environment_guidance=environment_guidance,
            omit_verification_conditions=omit_verification_conditions,
        )

        def check_rewrite(text: str, proposed: dict[str, str | None]) -> None:
            enforce_design_consistency(
                project_root, config, candidate=(artifact.output, text), drafts=proposed, required=require_consistency,
            )
            try:
                check_environment(text)
            except MissingTestEnvironment as exc:
                _warn_missing_test_environment(exc)

        if pending_rewrites is not None:
            pending_rewrites[artifact.output] = propose, check_rewrite
        else:
            text = propose()
            check_rewrite(text, drafts)
            drafts[artifact.output] = text
        return GenerationResult(node_id=artifact.node_id, path=output_path, status="generated")
    if not managed and drafts is None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
    combined_conventions = deepcopy(global_conventions) + deepcopy(artifact.conventions)
    keep_operation_flow_mirror = _existing_operation_flow_mirror(
        target if target is not None else resolve_project_path(root, artifact.output)
    )

    def render(body: str) -> str:
        return _render_document(
            artifact=artifact,
            global_conventions=global_conventions,
            depended_by=depended_by_map.get(artifact.node_id, []),
            body=body,
            keep_operation_flow_mirror=keep_operation_flow_mirror,
        )

    validate_contract = managed

    def check_candidate(body: str) -> None:
        nonlocal validate_contract
        if managed or check_emitted_contract:
            validate_contract = validate_contract or has_behavior_contract(body)
        if not validate_contract and role is None:
            return
        text = render(body)
        if validate_contract:
            try:
                enforce_design_consistency(
                    project_root, config, candidate=(artifact.output, text), drafts=drafts, required=require_consistency,
                )
            except DesignConsistencyError as exc:
                if rejected is not None and any(
                    artifact.output == issue.reporter or artifact.output in issue.documents for issue in exc.disagreements
                ):
                    rejected[artifact.output] = text
                raise
        check_environment(text)

    body = _generate_document_body(
        artifact=artifact,
        dependency_documents=dependency_documents,
        conventions=combined_conventions,
        ai_command=resolved_ai_command,
        project_root=project_root,
        feedback="\n".join(filter(None, [feedback, reference_feedback()])) if feedback else None,
        max_retries=body_max_retries,
        capabilities=capabilities,
        project_language=project_language,
        layout_placement=layout_placement,
        behavior_contract=managed, contract_is_required=lambda: validate_contract,
        validate_body=check_candidate if managed or check_emitted_contract or role is not None else None,
        operation_flow_owner_elsewhere=operation_flow_owner_elsewhere,
        test_environment_guidance=environment_guidance,
        behavior_retry_feedback=reference_feedback,
        omit_verification_conditions=omit_verification_conditions,
        include_dod_guidance=include_dod_guidance,
    )
    if drafts is not None:
        drafts[artifact.output] = render(body)
    else:
        protect_requirement_appendix(project_root, [Path(artifact.output)])
        if managed:
            output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(render(body), encoding="utf-8")
    return GenerationResult(node_id=artifact.node_id, path=output_path, status="generated")


def regenerate_artifact(
    project_root: Path,
    *,
    node_id: str | None = None,
    output_path: str | None = None,
    feedback: str | None = None,
    ai_command: str | None = None,
    environment_language: str | None = None,
    vb_registry_repair: bool = False,
) -> GenerationResult:
    """Regenerate a SINGLE wave artifact in place, scoped to one document.

    The thin seam the greenfield generate-time VB-registry repair uses: it
    rewrites ONLY the canonical VB doc (``docs/test/test_strategy.md``) with
    repair feedback, WITHOUT re-running the whole wave (which would clobber the
    sibling governance/design docs already generated). Reuses the exact wave
    plumbing (:func:`_generate_one_artifact` → ``_load_dependency_documents`` /
    ``_render_document`` / ``_generate_document_body``); only the artifact
    selection (by ``node_id`` or ``output``) and the forced overwrite differ.

    Identify the target by ``node_id`` (preferred) or ``output_path`` (the
    artifact's ``output``). Raises ``ValueError`` if no/!=1 wave artifact matches
    — an ambiguous or absent target must fail loudly, never silently no-op.
    """

    if not node_id and not output_path:
        raise ValueError("regenerate_artifact requires node_id or output_path")

    config = _load_project_config(project_root)
    artifacts = _load_wave_artifacts(config)

    def _matches(candidate: WaveArtifact) -> bool:
        if node_id is not None and candidate.node_id == node_id:
            return True
        if output_path is not None:
            want = output_path.replace("\\", "/").strip("/")
            have = str(candidate.output).replace("\\", "/").strip("/")
            if want == have:
                return True
        return False

    matched = [artifact for artifact in artifacts if _matches(artifact)]
    if not matched:
        target = node_id or output_path
        raise ValueError(f"wave_config has no artifact matching {target!r}")
    if len(matched) > 1:
        target = node_id or output_path
        raise ValueError(f"wave_config has {len(matched)} artifacts matching {target!r}; ambiguous")

    generate_artifact = _artifact_generator(
        project_root, config, artifacts, ai_command, environment_language=environment_language,
    )
    return generate_artifact(artifact=matched[0], feedback=feedback, vb_registry_repair=vb_registry_repair)


def reconcile_generated_design(
    project_root: Path, *, ai_command: str | None = None, wave: int | None = None,
    environment_language: str | None = None,
) -> None:
    """Reconcile already-written reports before the usual end-of-generation checks."""
    try:
        config = _load_project_config(project_root)
        enforce_design_consistency(project_root, config, complete=True, allow_missing=wave is not None)
    except DesignConsistencyError as exc:
        if not exc.disagreements:
            return
        artifacts = _load_wave_artifacts(config)
        if wave is not None:
            reporters = {issue.reporter for issue in exc.disagreements}
            if not any(artifact.wave == wave and artifact.output in reporters for artifact in artifacts):
                return
        generate_artifact = _artifact_generator(
            project_root, config, artifacts, ai_command, environment_language=environment_language,
        )
        if _reconcile_upstream_design(
            project_root, config, artifacts, generate_artifact, exc, ai_command=ai_command, complete=wave is None,
        ) is None:
            raise
    except (OSError, ValueError):
        pass  # Leave diagnostics unrelated to reported disagreements to the usual gates.


@dataclass(frozen=True)
class _ReconciliationAttempt:
    attempt: int
    stage: str
    document: str | None
    reason: str
    rewrites: dict[str, dict[str, Any]]


def _report_reconciliation_failure(
    project_root: Path,
    artifacts: list[WaveArtifact],
    original: DesignConsistencyError,
    *,
    skip_reason: str | None = None,
    rewrites: dict[str, list[str]] | None = None,
    attempts: tuple[_ReconciliationAttempt, ...] = (),
) -> None:
    """Add terminal diagnostics to the original error and append them to the audit log."""
    entry: dict[str, Any] = {
        "disagreements": [asdict(issue) for issue in original.disagreements],
        "attempts": [asdict(attempt) for attempt in attempts],
    }
    if skip_reason is not None:
        entry.update(outcome="skipped", reason=skip_reason)
        lines = ["Automatic design reconciliation skipped: " + " ".join(skip_reason.splitlines())]
    else:
        count = len(attempts)
        unit = "attempt" if count == 1 else "attempts"
        lines = [f"Automatic design reconciliation failed after {count} {unit}."]
        entry.update(outcome="failed", rewrites=[
            {"document": output, "follow": peers} for output, peers in (rewrites or {}).items()
        ])
        for output, peers in (rewrites or {}).items():
            lines.append(f"  Rewrite {output} to follow {', '.join(peers)}.")
        for attempt in attempts:
            phase = f"{attempt.stage} {attempt.document}" if attempt.document else attempt.stage
            reason = attempt.reason.replace("\n", "\n    ")
            lines.append(f"  Attempt {attempt.attempt} ({phase}): {reason}")

    try:
        parent = resolve_project_path(project_root, DESIGN_RECONCILIATION_FAILURE_LOG.parent)
        if parent is None:
            raise ValueError("invalid audit directory")
        log = parent / DESIGN_RECONCILIATION_FAILURE_LOG.name
        if (
            log.is_symlink() or (log.exists() and not log.is_file())
            or log == resolve_project_path(project_root, DESIGN_RECONCILIATION_LOG)
            or any(log == resolve_project_path(project_root, artifact.output) for artifact in artifacts)
        ):
            raise ValueError("invalid audit path")
        protect_requirement_appendix(project_root, [log])
        parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (OSError, ValueError, RuntimeError) as exc:
        lines.append(f"Could not record {DESIGN_RECONCILIATION_FAILURE_LOG}: {exc}")

    # Keep the original exception and its details for the existing CLI and pipeline handlers.
    original.args = (str(original) + "\n" + "\n".join(lines),)


def _reconcile_upstream_design(
    project_root: Path,
    config: dict[str, Any],
    artifacts: list[WaveArtifact],
    generate_artifact: Callable[..., GenerationResult],
    original: DesignConsistencyError,
    *,
    ai_command: str | None = None,
    feedback: str | None = None,
    complete: bool = False,
    rejected: dict[str, str] | None = None,
) -> GenerationResult | None:
    """Rewrite affected parties and recheck reporters before saving any draft."""
    from codd.planner import _load_requirement_documents

    budget = _body_max_retries(config)
    if not original.disagreements:
        return None

    def skip(reason: str) -> None:
        _report_reconciliation_failure(project_root, artifacts, original, skip_reason=reason)

    if not budget:
        return skip("generate.body_retry.max_retries is 0.")
    if design_consistency_disabled(config):
        return skip("Automatic design consistency checks are disabled.")

    # Sort stably so the within-wave tie-breaker matches generate_wave.
    ordered = sorted(artifacts, key=lambda artifact: artifact.wave)
    by_output = {artifact.output: artifact for artifact in ordered}
    rank = {artifact.output: index for index, artifact in enumerate(ordered)}
    dependencies = {artifact.node_id: [d["id"] for d in artifact.depends_on] for artifact in ordered}
    if len(by_output) != len(ordered) or len(dependencies) != len(ordered):
        return skip("The generation plan contains duplicate output paths or node IDs.")

    reporters = sorted({issue.reporter for issue in original.disagreements}, key=rank.__getitem__)
    rewrites: dict[str, list[DesignDisagreement]] = {}
    same_wave_reports: dict[int, list[tuple[tuple[str, ...], DesignDisagreement]]] = {}
    reports_by_output: dict[str, list[DesignDisagreement]] = {reporter: [] for reporter in reporters}
    for issue in original.disagreements:
        peers = [path for path in issue.documents if path != issue.reporter]
        for path in peers:
            if issue.reporter in issue.documents:
                if by_output[path].wave >= by_output[issue.reporter].wave:
                    return skip(f"{path} is not in an earlier wave than reporter {issue.reporter}.")
            elif rank[path] >= rank[issue.reporter]:
                return skip(f"{path} is not earlier than reporter {issue.reporter}.")
            if path in reporters:
                return skip(f"{path} reports its own unresolved disagreement.")
        target = max(issue.documents, key=rank.__getitem__)
        for path in peers:
            if path != target and by_output[path].wave == by_output[target].wave:
                pair = tuple(sorted(set(peers)))
                if len(pair) != 2 or issue.reporter in issue.documents:
                    return skip(f"{target} and {path} are in the same wave.")
                same_wave_reports.setdefault(by_output[target].wave, []).append((pair, issue))
                break
        else:
            rewrites.setdefault(target, []).append(issue)
        reports_by_output[issue.reporter].append(issue)

    targets = sorted(rewrites, key=rank.__getitem__)
    cited = {path for issue in original.disagreements for path in issue.documents}
    rejected = rejected or {}
    paths: dict[str, Path] = {}
    snapshots: dict[str, bytes | None] = {}
    contents: dict[str, str | None] = {}
    for output in (artifact.output for artifact in ordered if is_behavior_document(artifact.output)):
        path = resolve_project_path(project_root, output)
        if path is None:
            return skip(f"{output} resolves outside the project.")
        if path in paths.values():
            return skip(f"{output} resolves to the same file as another planned document.")
        paths[output] = path
        try:
            source = path.read_bytes() if path.is_file() else None
            snapshots[output] = source
            # A rejected draft can be newer than the published file, or have
            # no file yet. Validate that draft while retaining the disk snapshot.
            text = rejected.get(output)
            if text is None and source is not None:
                text = source.decode("utf-8")
            contents[output] = text
            if output in cited:
                if text is None:
                    return skip(f"Cited document {output} is missing.")
                contract = validate_document_role(
                    by_output[output], text, required=True,
                    operation_flow_owner_elsewhere=has_other_operation_flow_owner(config, output),
                )
                if contract is None:
                    return skip(f"Cited document {output} has no behavior declaration.")
                if output in reports_by_output:
                    current_reports = {(documents, quote) for _, documents, quote in contract.unresolved}
                    if any((issue.documents, issue.quote) not in current_reports for issue in reports_by_output[output]):
                        return skip(f"{output} changed after reporting its unresolved disagreements.")
                elif contract.unresolved:
                    return skip(f"{output} reports its own unresolved disagreement.")
        except (OSError, ValueError) as exc:
            return skip(f"Could not read or validate {output}: {exc}")

    try:
        requirements = tuple({
            doc.path: DependencyDocument(doc.node_id, Path(doc.path), doc.content)
            for doc in _load_requirement_documents(project_root, config)
            if doc.node_id is not None
        }.values())
    except (OSError, ValueError) as exc:
        return skip(f"Could not read requirement documents: {exc}")

    def body(text: str, anchor_ids: set[str] | None) -> str:
        prose = parse_frontmatter(strip_behavior_anchors(text, anchor_ids)).body
        # Regeneration normalizes line endings even when no prose changed.
        return prose.replace("\r\n", "\n").replace("\r", "\n") if anchor_ids is not None else prose

    def context(outputs: set[str]) -> tuple[WaveArtifact, ...]:
        return tuple(by_output[output] for output in sorted(outputs, key=rank.__getitem__))

    def describe(issues: list[DesignDisagreement], follow: list[str] | None = None) -> str:
        description = "\n".join(f"- {' and '.join(issue.documents)}: {issue.quote}" for issue in issues)
        if follow is not None:
            description += f"\n\nEarlier design documents to follow: {', '.join(follow)}"
        return description

    for reports in same_wave_reports.values():
        reports.sort(key=lambda report: report[0])
    resolved_command = _resolve_ai_command(config, ai_command, command_name="generate") if same_wave_reports else ""
    if same_wave_reports:
        generate_artifact = partial(generate_artifact, require_consistency=True)
    same_wave_selections: dict[tuple[tuple[str, ...], str], dict[str, _DesignRewrite]] = {}
    recheck = (
        "The cited upstream documents have been rewritten. Check them again. "
        "Report any remaining disagreements. Clear reports resolved by the provisional decisions."
    )
    waves = sorted(set(same_wave_reports) | {by_output[output].wave for output in targets})

    def evidence_for(pair: tuple[str, ...], issue: DesignDisagreement, drafts: dict[str, str | None]) -> str:
        candidates = [by_output[path] for path in sorted(contents) if path not in pair]
        left, right = (by_output[path].node_id for path in pair)
        direct = set(dependencies[left]).intersection(dependencies[right])
        upstreams = [upstream for upstream in candidates if upstream.node_id in direct] or [
            upstream for upstream in candidates
            if all(_depends_on(node, upstream.node_id, dependencies) for node in (left, right))
        ]
        common = []
        for upstream in upstreams:
            text = drafts[upstream.output]
            if text is None:
                raise ValueError(f"Common upstream document {upstream.output} is missing.")
            common.append(f"{upstream.output}:\n{design_reader_text(text, preserve_behavior_anchors=True)}")
        requirement_text = "\n\n".join(f"{doc.path}:\n{doc.content}" for doc in requirements)
        return (
            f"Reported disagreements:\n{describe([issue])}\n\n"
            f"Requirement documents:\n{requirement_text}\n\n"
            "Common upstream designs:\n" + "\n\n".join(common)
        )

    scoped_rewrites: dict[str, _DesignRewrite] = {}
    attempted_rewrites: dict[str, list[str]] = {}
    attempts: list[_ReconciliationAttempt] = []
    last_error: OSError | ValueError = original
    for number in range(1, budget + 1):
        drafts = contents | dict.fromkeys(reporters)
        reporter_evidence: dict[str, list[str]] = {}
        retry_feedback = "" if last_error is original else str(last_error)
        attempt_rewrites: dict[str, _DesignRewrite] = {}
        attempt_issues = {output: list(issues) for output, issues in rewrites.items()}
        stage, document = "rewrite", None
        try:
            results = {}

            def draft_rewrite(
                output: str, rewrite_inputs: dict[str, str | None],
                selection: _DesignRewrite | None = None, pending: dict[str, _PendingRewrite] | None = None,
            ) -> None:
                nonlocal stage, document
                stage, document = "rewrite", output
                if output in rewrites:
                    before = contents[output]
                    assert before is not None
                    original_issues = rewrites[output]
                    follow = {path for issue in original_issues for path in issue.documents if path != output}
                    attempted_rewrites[output] = [peer.output for peer in context(follow)]
                    # A reporter being rewritten also needs to reassess its third-party reports.
                    issues = reports_by_output.get(output, original_issues)
                    reasons = describe(issues, attempted_rewrites[output])
                    rewrite = scoped_rewrites.setdefault(
                        output, _DesignRewrite(before, reasons, requirements=requirements),
                    )
                    if output in reporter_evidence:
                        # This scoped rewrite is also the reporter's recheck. A subsequent
                        # unrestricted regeneration could undo it or change protected lines.
                        rewrite.reasons = "\n\n".join(filter(None, [
                            reasons, feedback, *reporter_evidence[output], recheck,
                        ]))
                    rewrite.scope_response = None
                    if selection is not None:
                        # Keep the pair out of each earlier-wave scope selection.
                        # Reuse these selections across attempts, never the combined prompt.
                        if not rewrite.reports:
                            for issue in original_issues:
                                peers = [path for path in attempted_rewrites[output] if path in issue.documents]
                                rewrite.reports += ((issue, _DesignRewrite(before, describe([issue], peers))),)
                        rewrite = replace(rewrite, reports=rewrite.reports + selection.reports)
                        rewrite.same_wave_context = (
                            f"{selection.same_wave_context}\nFor separate disagreements with earlier designs, "
                            "follow the earlier designs identified in the report above."
                        )
                        cited_paths = {path for issue in attempt_issues[output] for path in issue.documents}
                        for path in sorted(cited_paths - follow - {output}):
                            rewrite.same_wave_context += f"\n\nOriginal peer {path}:\n{contents[path]}"
                else:
                    assert selection is not None
                    issues = attempt_issues[output]
                    rewrite = selection
                peers = context({path for issue in issues for path in issue.documents if path != output})
                attempt_rewrites[output] = rewrite
                rewrite.selecting_scope = False
                rewrite.proposal = None
                diagnostic = f"Latest validation:\n{last_error}"
                if selection is not None and last_error is original:
                    diagnostic = None  # The selection already includes the relevant reports.
                results[output] = generate_artifact(
                    artifact=by_output[output], drafts=rewrite_inputs, context=peers, body_max_retries=0,
                    rewrite=rewrite, pending_rewrites=pending,
                    feedback=diagnostic,
                )

            def check_changed(output: str) -> None:
                before, after = contents[output], drafts[output]
                assert before is not None
                # Dropping a declaration must not turn its surviving anchor into new prose.
                anchor_ids = None
                if same_wave_reports:
                    anchor_ids = behavior_anchor_ids(before) | behavior_anchor_ids(after or "")
                old_body = body(before, anchor_ids)
                new_body = body(after, anchor_ids) if after is not None else ""
                original_body = without_behavior_contract(old_body).strip()
                if after is None or original_body == without_behavior_contract(new_body).strip():
                    raise ValueError(f"{output}: reconciliation did not change the document body")
                rewrite = attempt_rewrites.get(output)
                if rewrite is None or rewrite.edits is None:
                    return
                old, new = _reconciliation_body_lines(old_body), _reconciliation_body_lines(new_body)
                for issue, selection in rewrite.reports:
                    assert selection.scope is not None
                    replace_lines, insert_after = selection.scope
                    changed = old.copy()
                    for start, end, new_start, new_end in rewrite.edits:
                        allowed = start in insert_after if start == end else end in replace_lines
                        if allowed:
                            changed[start:end] = new[new_start:new_end]
                    if "".join(changed).strip() == original_body:
                        raise ValueError(
                            f"{output}: reconciliation did not change the document body "
                            f"for {issue.reporter}: {issue.quote}"
                        )

            for wave in waves:
                wave_targets = [output for output in targets if by_output[output].wave == wave]
                selected: dict[str, _DesignRewrite] = {}
                paired_originals: dict[str, str | None] = {}
                for pair, issue in same_wave_reports.get(wave, ()):
                    key = pair, issue.quote
                    stage, document = "select edit scope", ", ".join(pair)
                    evidence = evidence_for(pair, issue, drafts)
                    if key not in same_wave_selections:
                        candidates = {}
                        for output in pair:
                            before = contents[output]
                            assert before is not None
                            candidates[output] = _DesignRewrite(before, "")
                        try:
                            same_wave_selections[key] = _select_same_wave_scopes(
                                tuple(by_output[output] for output in pair), candidates,
                                evidence, resolved_command, retry_feedback, project_root,
                            )
                        except (OSError, ValueError):
                            for output, candidate in candidates.items():
                                if output in selected:
                                    selected[output].reports += ((issue, candidate),)
                                else:
                                    attempt_rewrites[output] = candidate
                            raise
                    reporter_evidence.setdefault(issue.reporter, []).append(evidence)
                    paired_originals.update({output: contents[output] for output in pair})
                    for output, selection in same_wave_selections[key].items():
                        attempt_issues.setdefault(output, []).append(issue)
                        rewrite = selected.setdefault(output, _DesignRewrite(selection.before, ""))
                        # Preserve every report for the audit, but give the writer
                        # each shared selection and its provisional decision once.
                        if all(previous is not selection for _, previous in rewrite.reports):
                            rewrite.same_wave_context = "\n\n".join(filter(None, [
                                rewrite.same_wave_context, evidence, selection.same_wave_context,
                            ]))
                        rewrite.reports += ((issue, selection),)
                        attempt_rewrites[output] = rewrite

                pending: dict[str, _PendingRewrite] = {}
                for output in sorted(set(wave_targets) | selected.keys(), key=rank.__getitem__):
                    if output not in selected:
                        draft_rewrite(output, drafts)
                        check_changed(output)
                    elif not pending:
                        # Both requests see the original peers. Only after collecting every
                        # response do we apply and validate edits against the combined drafts.
                        originals = drafts | paired_originals
                        for target, selection in sorted(selected.items()):
                            draft_rewrite(target, originals, selection, pending)
                        for target, (propose, _) in pending.items():
                            document = target
                            drafts[target] = propose()
                            check_changed(target)
                        for target, (_, check) in pending.items():
                            document = target
                            proposal = drafts[target]
                            assert proposal is not None
                            check(proposal, drafts)

            # Check rewritten documents first. Only third-party reporters still
            # need regeneration, with the same gate applied to every draft.
            stage, document = "check rewritten documents", None
            enforce_design_consistency(
                project_root, config, complete=True, drafts=drafts, allow_missing=True, required=bool(same_wave_reports),
            )
            for reporter in reporters:
                if reporter in rewrites:
                    continue
                stage, document = "regenerate reporter", reporter
                peers = {path for issue in reports_by_output[reporter] for path in issue.documents}
                evidence = "\n\n".join(reporter_evidence.get(reporter, ()))
                before = contents[reporter]
                results[reporter] = generate_artifact(
                    artifact=by_output[reporter], drafts=drafts,
                    context=context(peers - {reporter}), body_max_retries=0,
                    feedback="\n\n".join(filter(None, [
                        feedback,
                        f"{recheck}\n{last_error}",
                        evidence,
                    ])),
                )
                rewritten = drafts[reporter]
                assert rewritten is not None
                validate_operation_flow_update(before or "", rewritten, reporter)
                if reporter in reporter_evidence:
                    check_changed(reporter)
            stage, document = "check regenerated documents", None
            enforce_design_consistency(
                project_root, config, complete=True, drafts=drafts, allow_missing=not complete,
                required=bool(same_wave_reports),
            )
        except (OSError, ValueError) as exc:
            if stage == "rewrite" and document in attempt_rewrites and attempt_rewrites[document].selecting_scope:
                stage = "select edit scope"
            attempts.append(_ReconciliationAttempt(number, stage, document, str(exc), {
                output: rewrite.audit_details() for output, rewrite in attempt_rewrites.items()
            }))
            last_error = exc
            continue

        targets_written = sorted(attempt_issues, key=rank.__getitem__)
        updates = {output: drafts[output] for output in [*targets_written, *reporters]}
        if same_wave_reports:
            updates = {output: draft for output, draft in updates.items()
                       if draft is not None and draft.encode("utf-8") != snapshots[output]}
        affected = set(updates)
        # Existing dependents remain in place only after the check above. Their
        # prose may need review beyond the declared cases the checker can compare.
        review = [
            artifact.output for artifact in ordered if artifact.output not in affected
            and any(_depends_on(artifact.node_id, by_output[path].node_id, dependencies) for path in affected)
            and (project_root / artifact.output).is_file()
        ]
        diff = []
        for output, after in updates.items():
            assert after is not None
            before = (contents[output] or "").splitlines()
            after_lines = after.splitlines()
            sources = [("rejected draft" if output in rejected else "previous", before)]
            snapshot = snapshots[output]
            if output in rejected and snapshot is not None:
                saved = snapshot.decode("utf-8").splitlines()
                if saved != before:
                    sources.append(("previous", saved))
            for label, source in sources:
                diff.extend(unified_diff(
                    source, after_lines,
                    fromfile=f"{output} ({label})", tofile=f"{output} (provisional)", n=1, lineterm="",
                ))
        change = "\n".join(diff)
        entries = []
        for output in targets_written:
            if output not in updates:
                continue
            rewrite = attempt_rewrites[output]
            reports = (rewrite.audit_reports() if len(rewrite.reports) > 1
                       else [asdict(issue) for issue in attempt_issues[output]])
            for report in reports:
                entries.append(report | {"rewritten": output, "change": change, "review_dependents": review})
        _publish_reconciled_design(project_root, paths, snapshots, updates, entries, same_wave=bool(same_wave_reports))
        return results[reporters[0]]
    _report_reconciliation_failure(
        project_root, artifacts, original, rewrites=attempted_rewrites, attempts=tuple(attempts),
    )
    return None


def _publish_reconciled_design(
    project_root: Path,
    paths: dict[str, Path],
    snapshots: dict[str, bytes | None],
    drafts: dict[str, str | None],
    entries: list[dict[str, Any]],
    *,
    same_wave: bool = False,
) -> None:
    log = resolve_project_path(project_root, DESIGN_RECONCILIATION_LOG)
    if log is None or log in paths.values() or (log.exists() and not log.is_file()):
        raise ValueError(f"Invalid design reconciliation log path: {DESIGN_RECONCILIATION_LOG}")
    protect_requirement_appendix(project_root, [log, *(paths[output] for output in drafts)])
    log.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries).encode("utf-8")
    previous_log = log.read_bytes() if log.is_file() else None
    for output, path in paths.items():
        if (path.read_bytes() if path.is_file() else None) != snapshots[output]:
            raise ValueError(f"{output}: document changed during design reconciliation; retry generation")
    written = []
    pending_log = None
    try:
        for output, draft in drafts.items():
            assert draft is not None
            path = paths[output]
            path.parent.mkdir(parents=True, exist_ok=True)
            written.append(output)
            path.write_bytes(draft.encode("utf-8"))
        # A failed append can leave a partial entry that describes rolled-back
        # documents. Replace the log only after the full new contents are ready.
        with NamedTemporaryFile(dir=log.parent, prefix=f".{log.name}.", delete=False) as handle:
            pending_log = Path(handle.name)
            handle.write((previous_log or b"") + payload)
        if (log.read_bytes() if log.is_file() else None) != previous_log:
            raise ValueError("Design reconciliation log changed during publication; retry generation")
        pending_log.replace(log)
    except BaseException as exc:
        failures = []
        for output in reversed(written):
            previous = snapshots[output]
            path = paths[output]
            if same_wave and previous is not None:
                try:
                    if path.is_file() and path.read_bytes() == previous:
                        continue
                except OSError:
                    pass  # The file may still be writable. Try the snapshot below.
            try:
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(previous)
            except OSError as error:
                if not same_wave:
                    raise
                failures.append(f"{output}: {error}")
        details = f"\nCould not restore: {', '.join(failures)}" if failures else ""
        if same_wave and pending_log is not None:
            try:
                pending_log.unlink(missing_ok=True)
            except OSError as error:
                details += f"\nCould not remove {pending_log}: {error}"
        if details:
            raise OSError(f"{exc}{details}") from exc
        raise
    finally:
        if not same_wave and pending_log is not None:
            pending_log.unlink(missing_ok=True)


def design_reconciliation_notice(project_root: Path) -> str | None:
    """Point to the durable decision log and list existing dependents for review."""
    log = resolve_project_path(project_root, DESIGN_RECONCILIATION_LOG)
    if log is None or not log.is_file():
        return None
    try:
        if design_consistency_disabled(_load_project_config(project_root)):
            return None
    except (OSError, ValueError):
        return None
    notice = f"Provisional design decisions: {DESIGN_RECONCILIATION_LOG.as_posix()}"
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return notice
    review = set()
    for line in lines:
        try:
            review.update(json.loads(line)["review_dependents"])
        except (ValueError, KeyError, TypeError):
            continue
    if review:
        notice += "\nReview existing dependent documents: " + ", ".join(sorted(review))
    return notice


def _behavior_case_catalog(
    project_root: Path, artifact: WaveArtifact, artifacts: list[WaveArtifact], *,
    drafts: dict[str, str | None] | None = None, include_legacy: bool = False,
) -> list[dict[str, Any]]:
    dependencies = {item.node_id: [edge["id"] for edge in item.depends_on] for item in artifacts}
    drafts = drafts if drafts is not None else {}
    catalog: list[dict[str, Any]] = []
    for item in artifacts:
        if item.node_id == artifact.node_id or not is_behavior_document(item.output):
            continue
        reachable = _depends_on(artifact.node_id, item.node_id, dependencies)
        neighbor = include_legacy and (
            item.node_id in dependencies[artifact.node_id] or bool(set(item.modules).intersection(artifact.modules))
        )
        if not neighbor and not (reachable and is_behavior_owner_document(item.output)):
            continue
        try:
            if item.output in drafts:
                content = drafts[item.output]
            else:
                peer = resolve_project_path(project_root, item.output)
                content = peer.read_text(encoding="utf-8") if peer is not None and peer.is_file() else None
            contract = parse_behavior_contract(content, item.output) if content is not None else None
        except (OSError, ValueError):
            continue  # Stale peer evidence is reported by the project check.
        if contract is None:
            continue
        cases = []
        for case in contract.cases:
            if isinstance(case, BehaviorReference):
                if neighbor:
                    cases.append({"spec": case.spec, "case_ref": case.describe(), "outcome": case.outcome})
                continue
            owned = case.spec in contract.owns
            if not neighbor and not (reachable and owned and case.case_id is not None):
                continue
            entry = {
                "spec": case.spec, "surface": case.key[0], "input_json": case.key[1],
                "conditions_json": case.key[2], "outcome": case.outcome,
            }
            if reachable and owned and case.case_id is not None:
                entry["case_ref"] = f"{case.spec}#{case.case_id}"
            cases.append(entry)
        if neighbor:
            catalog.append({"document": item.output, "owns": list(contract.owns), "cases": cases})
        elif cases:
            catalog.append({"document": item.output, "cases": cases})
    return catalog


def _public_case_owner(project_root: Path, artifact: WaveArtifact) -> BehaviorContract | None:
    """Read the planned owner's declaration, retaining older documents without a node id."""
    path = resolve_project_path(project_root, artifact.output)
    if path is None or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    document = parse_frontmatter(text, yaml_loader=StrictDesignLoader)
    if document.error or any(
        "node_id" in metadata and metadata["node_id"] != artifact.node_id
        for metadata in (document.mapping, codd_block(document.mapping) or {})
    ):
        return None
    contract = validate_document_role(artifact, text, required=False, operation_flow_owner_elsewhere=True)
    return contract if contract and not contract.operations and not contract.unresolved else None


def _has_public_case(
    project_root: Path, artifacts: list[WaveArtifact], owner: WaveArtifact, contract: BehaviorContract, name: str,
) -> bool:
    """Use an owned success, a cited dependency, or a later owner applying this flow."""
    ordered = sorted(artifacts, key=lambda item: item.wave)
    rank = {item.output: i for i, item in enumerate(ordered)}
    dependencies = {item.node_id: [edge["id"] for edge in item.depends_on] for item in ordered}
    if len(rank) != len(ordered) or len(dependencies) != len(ordered):
        return False
    sources = _planned_spec_owners(ordered)
    successes: set[tuple[str, str]] = set()
    references = [case for case in contract.cases if isinstance(case, BehaviorReference)]
    cited = {case.spec for case in references}
    accepted = {(case.spec, case.target_id) for case in references if case.outcome == "accept"}
    for item in ordered:
        if not is_behavior_owner_document(item.output):
            continue
        earlier = rank[item.output] < rank[owner.output]
        if item is owner:
            evidence = contract
        else:
            if earlier:
                if not accepted or (item.behavior_owners is not None and cited.isdisjoint(item.behavior_owners)):
                    continue
                source, consumer = item, owner
            else:
                # A later specification must be assigned and depend on the
                # flow. A forward reference cannot establish that relationship.
                if not item.behavior_owners or not cited.isdisjoint(item.behavior_owners):
                    continue
                source, consumer = owner, item
            if (not _depends_on(consumer.node_id, source.node_id, dependencies)
                    or _depends_on(source.node_id, consumer.node_id, dependencies)):
                continue
            evidence = _public_case_owner(project_root, item)
            if not evidence:
                continue
        # Legacy plans can omit behavior_owners. Two declarations of the
        # same specification cannot be distinguished by a case_ref alone.
        for spec in evidence.owns:
            sources.setdefault(spec, set()).add(item.output)
        for case in evidence.cases:
            if not isinstance(case, BehaviorCase) or case.outcome != "accept" or case.key[0] != name:
                continue
            if earlier and (case.spec, case.case_id) not in accepted:
                continue
            if case.spec in evidence.owns:
                successes.add((case.spec, item.output))
    return any(sources[spec] == {output} for spec, output in successes)


def _public_entry_name(flow: object) -> str | None:
    """Use the same explicit name for the dependent specification and the scaffold."""
    names = set()
    for operation in operation_flow_operations(flow):
        if "entry_point" not in operation:
            continue
        name, invocation = operation["entry_point"], operation.get("invocation")
        if not isinstance(name, str) or not isinstance(invocation, str):
            return None
        if invocation.split(maxsplit=1)[:1] != [name] or re.search(r"[\x00\r\n;&`]|\s\||\$\(", invocation):
            return None
        names.add(name)
    return names.pop() if len(names) == 1 else None


def declared_public_command(
    project_root: Path, config: dict[str, Any], *, matches_invocation: Callable[[str], bool] | None = None,
) -> str | None:
    """Read a single installed name corroborated by a public case in its owning design."""
    if design_consistency_disabled(config) or not config.get("wave_config"):
        return None
    artifacts = _load_wave_artifacts(config)
    owners = [artifact for artifact in artifacts if artifact.owns_operation_flow]
    if len(owners) != 1 or not is_behavior_owner_document(owners[0].output):
        return None
    if _resolve_generation_capabilities(config, project_root).e2e_modality != "cli":
        return None
    owner = owners[0]
    path = resolve_project_path(project_root, owner.output)
    if path is None or not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    document = parse_frontmatter(text, yaml_loader=StrictDesignLoader)
    declaration = design_operation_flow(document, strict=True)
    if (not declaration or (codd_block(document.mapping) or {}).get("node_id") != owner.node_id
            or document.mapping.get("node_id", owner.node_id) != owner.node_id):
        return None
    flow, fence = declaration
    if not flow or not fence:
        return None
    # A nested YAML example is not an instruction to install a command.
    line = document.body.count("\n", 0, fence.start()) + 1
    if not any(n == line and opening for n, _, opening in _body_lines(document.body)):
        return None
    name = _public_entry_name(flow)
    if not name:
        return None
    if matches_invocation:
        for operation in flow["operations"]:
            call = operation.get("invocation")
            if "entry_point" not in operation and isinstance(call, str) and not matches_invocation(call):
                return None
    # entry_point is also used for non-command operations.
    contract = validate_document_role(owner, text, required=False)
    if not contract or contract.unresolved:
        return None
    return name if _has_public_case(project_root, artifacts, owner, contract, name) else None


def _insert_extracted_anchors(source: str, placements: Any) -> str:
    """Insert tags at AI-selected lines in the original, without copying any prose."""
    if not isinstance(placements, dict) or placements.keys() != {"anchors"} or not isinstance(placements["anchors"], dict):
        raise ValueError("expected an anchors mapping after the behavior block")
    prose = dict(behavior_prose_lines(source))
    lines = source.splitlines(keepends=True)
    insertions: dict[int, dict[int, list[str]]] = {}
    for anchor, position in placements["anchors"].items():
        if not isinstance(anchor, str) or not BEHAVIOR_ANCHOR_ID.fullmatch(anchor):
            raise ValueError(f"invalid behavior anchor id {anchor!r}")
        if (isinstance(position, list) and len(position) == 2
                and all(type(value) is int for value in position)):
            number, cell = position
        elif type(position) is int:
            number, cell = position, None
        else:
            raise ValueError(f"{anchor}: expected a line number or [line, cell]")
        line = prose.get(number, "")
        if not line.strip() or re.match(r"^\s*#", line):
            raise ValueError(f"{anchor}: line {number} must contain supporting prose outside headings and code fences")
        if line.lstrip().startswith("|"):
            delimiters = list(re.finditer(r"(?<!\\)\|", line))
            if cell is None or not 2 <= cell <= len(delimiters):
                raise ValueError(f"{anchor}: choose a prose cell after the first column on line {number}")
            start = delimiters[cell - 1].end()
            end = delimiters[cell].start() if cell < len(delimiters) else len(line)
            if not line[start:end].strip():
                raise ValueError(f"{anchor}: cell {cell} on line {number} has no supporting prose")
            offset = end - len(line[start:end].lstrip())
        else:
            if cell is not None:
                raise ValueError(f"{anchor}: line {number} is not a table row")
            prefix = re.match(r"^[ \t]*(?:>[ \t]*)*(?:(?:[-+*]|\d+[.)])[ \t]+)?", line)
            assert prefix is not None
            offset = prefix.end()
        insertions.setdefault(number, {}).setdefault(offset, []).append(f'<a id="{anchor}"></a>')
    for number, offsets in insertions.items():
        line = lines[number - 1]
        for offset, tags in sorted(offsets.items(), reverse=True):
            line = line[:offset] + "".join(tags) + line[offset:]
        lines[number - 1] = line
    return "".join(lines)


def reconcile_design_artifact(
    project_root: Path, node_id: str, *, ai_command: str | None = None, force: bool = False,
    feedback: str | None = None,
) -> Path:
    """Attach declarations and anchors to one existing document."""
    config = _load_project_config(project_root)
    artifacts = _load_wave_artifacts(config, include_behavior_ownership=True)
    matches = [item for item in artifacts if item.node_id == node_id and is_behavior_document(item.output)]
    if len(matches) != 1:
        raise ValueError(f"expected one planned design or test document for {node_id!r}")
    artifact = matches[0]
    path = resolve_project_path(project_root, artifact.output)
    if path is None:
        raise ValueError(f"{artifact.output}: design output escapes the project")
    original = path.read_bytes().decode("utf-8")
    source = without_behavior_contract(original)
    if source != original and not force:
        raise ValueError(f"{artifact.output}: declarations already exist. Use --force to refresh the block and its anchors.")
    anchor_ids = behavior_anchor_ids(original)
    plain_source = without_behavior_contract(strip_behavior_anchors(original, anchor_ids))
    existing = ""
    if anchor_ids:
        first, last = _contract_blocks(original)[0]
        block = "".join(original.splitlines(keepends=True)[first:last + 1])
        existing = (
            "Keep the same case ids for unchanged cases. The existing anchors are in the source below.\n"
            f"Existing declarations:\n{block}\n"
        )
    numbered = "\n".join(f"{number}: {line}" for number, line in enumerate(plain_source.splitlines(), 1))
    catalog = _behavior_case_catalog(project_root, artifact, artifacts, include_legacy=True)

    if not is_behavior_owner_document(artifact.output):
        ownership = "Emit owns: {}. This document applies or tests upstream specifications. VB ids are separate."
    elif artifact.behavior_owners is not None:
        ownership = f"Planned specification ids owned here: {list(artifact.behavior_owners)}."
    else:
        ownership = "Use the document's assigned responsibilities and existing decisions to identify ownership."
    base_prompt = (
        f"Extract design behavior declarations from {artifact.output} ({artifact.node_id}).\n"
        f"{CONTRACT_GUIDANCE}\n"
        f"{ownership}\n"
        "Keep the existing text as evidence. An opposing assertion in this document "
        "must be preserved even if a neighboring document says otherwise. "
        "Return one codd-behavior fenced block followed by an unfenced YAML mapping named anchors. "
        "For each local anchor id, give its supporting line number from the numbered source. "
        "For a table use [line, cell] with a 1-based cell number after the first column. "
        "For example, anchors: {b-spec-id: 7, b-c1: [12, 3]}. Use anchors: {} when empty. "
        "CoDD will insert the tags. Do not return any of the existing text or propose edits.\n\n"
        f"Prioritize these review questions before selecting other boundary cases:\n{feedback or '(none)'}\n\n"
        f"Existing neighbor declarations:\n{yaml.safe_dump(catalog, allow_unicode=True)}\n"
        f"{existing}"
        f"--- BEGIN SOURCE {artifact.output} ---\n{source}\n--- END SOURCE ---\n\n"
        f"Numbered source for anchor placement:\n{numbered}\n"
    )
    command = _resolve_ai_command(config, ai_command, command_name="generate")
    newline = "\r\n" if "\r\n" in source else "\n"
    separator = newline * (0 if source.endswith(newline * 2) else 1 if source.endswith(newline) else 2)
    prompt = base_prompt
    retries = _body_max_retries(config)
    operation_flow_owner_elsewhere = has_other_operation_flow_owner(config, artifact.output)
    for attempt in range(retries + 1):
        response = _invoke_ai_command(command, prompt).strip()
        try:
            blocks = _contract_blocks(response)
            if len(blocks) != 1 or blocks[0][0] != 0:
                raise ValueError(f"{artifact.output}: expected one fenced codd-behavior block from AI")
            _, last = blocks[0]
            lines = response.splitlines()
            block = newline.join(lines[:last + 1]) + newline
            if last == len(lines) - 1:
                # Keep accepting the historical block-only extraction response.
                updated = f"{source}{separator}{block}"
            else:
                placements = yaml.load("\n".join(lines[last + 1:]), Loader=StrictDesignLoader)
                anchored = _insert_extracted_anchors(plain_source, placements)
                undeclared = placements["anchors"].keys() - behavior_anchor_ids(block)
                if undeclared:
                    raise ValueError(f"placements for undeclared behavior anchor ids: {sorted(undeclared)}")
                boundary = "" if anchored.endswith(("\n", "\r")) else separator
                updated = f"{anchored}{boundary}{block}"
            validate_document_role(
                artifact, updated, required=True,
                operation_flow_owner_elsewhere=operation_flow_owner_elsewhere,
            )
            break
        except (ValueError, yaml.YAMLError) as exc:
            if attempt == retries:
                raise ValueError(str(exc)) from exc
            prompt = f"{base_prompt}\nPrevious extraction rejected: {exc}\nCorrect the block and anchor placements.\n"
    if path.read_bytes().decode("utf-8") != original:
        raise ValueError(f"{artifact.output}: document changed during extraction; run again")
    protect_requirement_appendix(project_root, [path])
    path.write_bytes(updated.encode("utf-8"))
    # Retain the evidence even on RED. The command never resolves a conflict by
    # choosing a winner or altering the source passages.
    try:
        enforce_design_consistency(project_root, config, required=True)
    except DesignConsistencyError as exc:
        raise ValueError(f"Behavior declarations written to {artifact.output}.\n{exc}") from exc
    return path


def _enforce_vb_declaration_coherence(
    project_root: Path,
    config: dict[str, Any],
    results: list[GenerationResult],
) -> None:
    """Fail generation if the generated test docs declare an incoherent VB space.

    Deterministic cross-document post-check (defaults-must-not-flake): after the
    test docs are written, parse every discovered VB table and reject:

    * a non-canonical test doc with first-column ``VB-*`` rows (a model that
      ignored the reference-only instruction), and
    * two docs declaring the same normalized VB id with DIFFERENT descriptions
      (an incoherent namespace where one id means two things).

    Identical duplicates (same id+description) only warn. Treated as a
    generation defect — NOT a coverage gap — so it is never "fixed" by stuffing
    duplicate markers. Runs only when this wave generated at least one test doc
    so unrelated waves are unaffected.
    """

    if not any(
        result.status == "generated" and _infer_doc_type(str(result.path)) == "test"
        for result in results
    ):
        return

    from codd.verifiable_behavior_audit import parse_vb_tables_by_doc, validate_vb_declarations

    behaviors_by_doc = parse_vb_tables_by_doc(project_root, config=config)
    # Newly generated output must be canonical by construction → strict.
    issues = validate_vb_declarations(behaviors_by_doc, strict=True)
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        detail = "\n".join(f"  - {issue.message}" for issue in errors)
        raise ValueError(
            "Generated test documents declare an incoherent verifiable-behavior namespace:\n"
            f"{detail}\n"
            "Exactly one document (docs/test/test_strategy.md) must declare VB ids; all other "
            "test docs must reference canonical VB ids in a later column."
        )


def _load_project_config(project_root: Path) -> dict[str, Any]:
    return load_project_config(project_root)


def _body_max_retries(config: dict[str, Any]) -> int:
    """Read `generate.body_retry.max_retries` (0 disables the retry loop)."""
    generate_cfg = config.get("generate")
    if isinstance(generate_cfg, dict):
        body_retry = generate_cfg.get("body_retry")
        if isinstance(body_retry, dict):
            value = body_retry.get("max_retries")
            if isinstance(value, int) and value >= 0:
                return value
    return DEFAULT_BODY_MAX_RETRIES


def _load_wave_artifacts(
    config: dict[str, Any], *, include_behavior_ownership: bool | None = None,
    include_required_artifact_mapping: bool = True,
) -> list[WaveArtifact]:
    if include_behavior_ownership is None:
        include_behavior_ownership = not design_consistency_disabled(config)
    wave_config = config.get("wave_config")
    if not isinstance(wave_config, dict) or not wave_config:
        raise ValueError(
            "codd.yaml is missing wave_config. "
            "Run 'codd plan --init' to generate it from your requirements, "
            "or 'codd generate' will auto-generate it for you."
        )

    artifacts: list[WaveArtifact] = []
    for wave_key, entries in wave_config.items():
        try:
            wave = int(wave_key)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"wave_config key must be an integer wave number, got {wave_key!r}") from exc

        if not isinstance(entries, list):
            raise ValueError(f"wave_config[{wave_key!r}] must be a list of artifacts")

        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"wave_config[{wave_key!r}] entries must be mappings")

            missing = [field for field in ("node_id", "output", "title") if not entry.get(field)]
            if missing:
                raise ValueError(
                    f"wave_config[{wave_key!r}] entry is missing required fields: {', '.join(missing)}"
                )

            owners = None
            owns_operation_flow = None
            if include_behavior_ownership:
                owners = entry.get("behavior_owners")
                if "behavior_owners" in entry and (
                    not isinstance(owners, list)
                    or any(not isinstance(item, str) or not item.strip() for item in owners)
                    or len(set(owners)) != len(owners)
                ):
                    raise ValueError(f"{entry['output']}: behavior_owners must be a list of unique ids")

            # The saved selection assigns the model independently of behavior consistency.
            if include_behavior_ownership or (
                include_required_artifact_mapping and entry.get("required_artifact_id") is not None
            ):
                owns_operation_flow = entry.get("owns_operation_flow")
                if "owns_operation_flow" in entry and not isinstance(owns_operation_flow, bool):
                    raise ValueError(f"{entry['output']}: owns_operation_flow must be true or false")

            artifact_id = scope = actor_facing = None
            if include_required_artifact_mapping:
                artifact_id = entry.get("required_artifact_id")
                scope = entry.get("required_artifact_scope")
                actor_facing = entry.get("owns_actor_facing")
                if artifact_id is not None and (not isinstance(artifact_id, str) or not artifact_id.strip()):
                    raise ValueError(f"{entry['output']}: required_artifact_id must be a non-empty string")
                if actor_facing is not None and not isinstance(actor_facing, bool):
                    raise ValueError(f"{entry['output']}: owns_actor_facing must be true or false")
                if scope is not None and (
                    not isinstance(scope, dict) or any(not isinstance(value, str) for value in scope.values())
                ):
                    raise ValueError(f"{entry['output']}: required_artifact_scope must map fields to text")

            artifacts.append(
                WaveArtifact(
                    wave=wave,
                    node_id=str(entry["node_id"]),
                    output=str(entry["output"]),
                    title=str(entry["title"]),
                    depends_on=_normalize_dependencies(entry.get("depends_on", [])),
                    conventions=_normalize_conventions(entry.get("conventions", [])),
                    modules=_normalize_modules(entry.get("modules", [])),
                    behavior_owners=tuple(owners) if owners is not None else None,
                    owns_operation_flow=owns_operation_flow,
                    required_artifact_id=artifact_id,
                    required_artifact_scope=scope,
                    owns_actor_facing=actor_facing,
                )
            )

    return artifacts


def _normalize_dependencies(entries: Any) -> list[dict[str, Any]]:
    if not entries:
        return []
    if not isinstance(entries, list):
        raise ValueError("depends_on must be a list")

    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, str):
            data: dict[str, Any] = {"id": entry}
        elif isinstance(entry, dict):
            data = deepcopy(entry)
        else:
            raise ValueError(f"depends_on entries must be strings or mappings, got {type(entry).__name__}")

        node_id = data.get("id") or data.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("depends_on entries require a non-empty id")

        data["id"] = node_id
        data.setdefault("relation", DEFAULT_RELATION)
        data.setdefault("semantic", DEFAULT_SEMANTIC)
        normalized.append(data)

    return normalized


def _normalize_conventions(entries: Any) -> list[dict[str, Any]]:
    if not entries:
        return []
    if not isinstance(entries, list):
        raise ValueError("conventions must be a list")

    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, str):
            normalized.append({"targets": [entry], "reason": ""})
            continue
        if not isinstance(entry, dict):
            raise ValueError(f"conventions entries must be strings or mappings, got {type(entry).__name__}")

        data = deepcopy(entry)
        targets = data.get("targets", [])
        if isinstance(targets, str):
            data["targets"] = [targets]
        elif isinstance(targets, list):
            data["targets"] = [target for target in targets if isinstance(target, str)]
        else:
            raise ValueError("convention targets must be a string or list of strings")
        data.setdefault("reason", "")
        normalized.append(data)

    return normalized


def _normalize_modules(entries: Any) -> list[str]:
    if not entries:
        return []
    if not isinstance(entries, list):
        raise ValueError("modules must be a list of strings")
    return [str(m) for m in entries if isinstance(m, str) and m.strip()]


def _build_depended_by_map(artifacts: list[WaveArtifact]) -> dict[str, list[dict[str, Any]]]:
    depended_by: dict[str, list[dict[str, Any]]] = {artifact.node_id: [] for artifact in artifacts}

    for artifact in artifacts:
        for dependent in artifacts:
            if dependent.wave <= artifact.wave:
                continue

            for dependency in dependent.depends_on:
                if dependency["id"] != artifact.node_id:
                    continue

                reverse = {"id": dependent.node_id}
                for key, value in dependency.items():
                    if key == "id":
                        continue
                    reverse[key] = deepcopy(value)
                depended_by[artifact.node_id].append(reverse)

    return depended_by


def _existing_operation_flow_mirror(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_file() and has_operation_flow_mirror(read_frontmatter(path, strict=True) or {})
    except Exception:
        return True


def _render_document(
    artifact: WaveArtifact,
    global_conventions: list[dict[str, Any]],
    depended_by: list[dict[str, Any]],
    body: str,
    restoration_meta: dict[str, Any] | None = None,
    *,
    keep_operation_flow_mirror: bool = False,
) -> str:
    # For test code files, use comment-style headers instead of YAML frontmatter
    if _is_test_code_output(artifact.output):
        dep_paths = [d.get("id", "") for d in artifact.depends_on]
        header_lines = [f"// @generated-from: {path}" for path in dep_paths]
        header_lines.append("// @generated-by: codd generate")
        header_lines.append(f"// @codd-node-id: {artifact.node_id}")
        header = "\n".join(header_lines)
        # Strip any markdown fences the AI might have wrapped the code in
        cleaned = body.strip()
        if cleaned.startswith("```"):
            first_newline = cleaned.index("\n") if "\n" in cleaned else len(cleaned)
            cleaned = cleaned[first_newline + 1:]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        return f"{header}\n\n{cleaned.strip()}\n"

    doc_type = _infer_doc_type(artifact.output)
    codd_block = {
        "node_id": artifact.node_id,
        "type": doc_type,
        "depends_on": deepcopy(artifact.depends_on),
        "depended_by": deepcopy(depended_by),
        "conventions": deepcopy(global_conventions) + deepcopy(artifact.conventions),
    }
    if artifact.modules:
        codd_block["modules"] = list(artifact.modules)
    if doc_type == "requirement" or keep_operation_flow_mirror:
        _lift_operation_flow(codd_block, body)
    else:
        # Keep generation-time diagnostics for the body declaration.
        _extract_operation_flow_contract(body)
    # Restoration-only, additive provenance / confidence / open-questions blocks.
    # Greenfield generation passes restoration_meta=None, so generated docs are
    # byte-for-byte unchanged. The DAG scanner reads only known codd: keys and
    # tolerates these extra sibling keys (see scanner._extract_frontmatter).
    if restoration_meta:
        for key, value in restoration_meta.items():
            if value:
                codd_block[key] = value
    return f"{render_frontmatter({'codd': codd_block})}\n{body.rstrip()}\n"


def _lift_operation_flow(metadata: dict[str, Any], body: str, *, previous_body: str | None = None) -> bool:
    """Mirror the body declaration and report whether the metadata changed."""
    flow = _extract_operation_flow_contract(body)
    if flow is not None and metadata.get("operation_flow") != flow:
        metadata["operation_flow"] = flow
        return True
    # Older documents may declare the flow only in frontmatter.
    if (flow is None and "operation_flow" in metadata and previous_body is not None
            and _extract_operation_flow_contract(previous_body) is not None):
        del metadata["operation_flow"]
        return True
    return False


def _extract_operation_flow_contract(body: str, *, strict: bool = False) -> dict[str, Any] | None:
    """Find a design-time operation_flow YAML block in a generated document body."""
    return _read_operation_flow_contract(body, strict=strict)[0]


def _read_operation_flow_contract(
    body: str, *, strict: bool = False, tolerate_invalid_examples: bool = False,
) -> tuple[dict[str, Any] | None, re.Match[str] | None]:
    found = None
    fence = None
    # Documents without a behavior contract do not undergo role validation.
    # Only actual outer fences can declare a flow there. Keep the existing
    # strict diagnostics over the full source for role-checked documents.
    openings = None
    if strict and not has_behavior_contract(body):
        openings = {n for n, _, opening in _body_lines(body) if opening}
    for match in re.finditer(r"```(?:yaml|yml)\s*\n(?P<body>.*?)\n```", body, flags=re.IGNORECASE | re.DOTALL):
        if openings is not None and body.count("\n", 0, match.start()) + 1 not in openings:
            continue
        yaml_body = match.group("body")
        try:
            loader = StrictDesignLoader if strict else yaml.SafeLoader
            payload = yaml.load(yaml_body, Loader=loader) or {}
        except (TypeError, yaml.YAMLError) as exc:
            if strict and re.search(r"(?m)^\s*operation_flow\s*:", yaml_body):
                raise ValueError(f"Invalid operation_flow YAML: {exc}") from exc
            continue
        except ValueError:
            # The YAML loader can raise directly for invalid scalar values.
            if not tolerate_invalid_examples:
                raise
            continue
        if not isinstance(payload, dict):
            continue
        codd_meta = payload.get("codd")
        entries = [mapping["operation_flow"] for mapping in (payload, codd_meta)
                   if isinstance(mapping, dict) and "operation_flow" in mapping]
        if not entries:
            continue
        if strict and (found is not None or len(entries) > 1):
            raise ValueError("Only one operation_flow body declaration is allowed")
        flow = next((entry for entry in entries if entry is not None), None)
        normalized = normalize_operation_flow(flow, source="generated_document.operation_flow", strict=strict)
        if normalized is not None:
            if not strict:
                return normalized, match
            found = normalized
            fence = match
        elif strict:
            raise ValueError("operation_flow must be a mapping")
    return found, fence


def extract_restoration_meta(body: str) -> dict[str, Any] | None:
    """Lift a restoration evidence block (``codd_restoration:``) from a body.

    Brownfield restoration asks the AI to emit one fenced YAML block carrying the
    machine-readable provenance / confidence-band / open-questions metadata that
    the *deterministic* facts cannot by themselves express (mapping prose claims
    to the evidence that backs them). CoDD lifts that block out of the prose into
    document frontmatter, so
    a downstream report (R3) can inspect "how far restoration got" without
    re-parsing prose. Returns the recognized sub-keys only, or ``None``.

    Greenfield generation never injects this block, so generated docs are
    unaffected.
    """

    recognized = RESTORATION_METADATA_KEYS
    for match in re.finditer(
        r"```(?:yaml|yml)\s*\n(?P<body>.*?)\n```", body, flags=re.IGNORECASE | re.DOTALL
    ):
        try:
            payload = yaml.safe_load(match.group("body")) or {}
        except yaml.YAMLError:
            continue
        if not isinstance(payload, dict):
            continue
        block = payload.get("codd_restoration")
        if not isinstance(block, dict):
            # Also tolerate the keys living directly at top level of the block.
            if not any(k in payload for k in recognized):
                continue
            block = payload
        meta: dict[str, Any] = {}
        for key in recognized:
            value = block.get(key)
            if value:
                meta[key] = value
        if meta:
            return meta
    return None


def _infer_doc_type(output_path: str) -> str:
    parts = PurePosixPath(output_path).parts
    if len(parts) >= 3 and parts[0] == "docs":
        return DOC_TYPE_BY_DIR.get(parts[1], "document")
    return "document"


def _omit_verification_conditions(project_root: Path, config: dict[str, Any], output: str) -> bool:
    if (
        _infer_doc_type(output) not in {"design", "plan", "governance", "operations"}
        and not is_behavior_owner_document(output)
    ):
        return False

    # Any doubt keeps the original guidance.
    try:
        target = resolve_project_path(project_root, output)
        if target is None:
            return False

        # Acceptance can override the requirement paths for its own reader only.
        requirement_docs = requirement_reconciliation_settings(config).docs
        acceptance_docs = acceptance_settings(config).docs
        read_docs = discover_requirement_docs(project_root, config)
        if acceptance_docs != requirement_docs:
            overlay = dict(config.get("requirement_reconciliation") or {})
            overlay["docs"] = list(acceptance_docs)
            acceptance_config = {**config, "requirement_reconciliation": overlay}
            read_docs.extend(discover_requirement_docs(project_root, acceptance_config))

        # Pinning the VB registry does not restrict the reference audit.
        coverage = config.get("test_coverage")
        coverage_docs = coverage.get("docs") if isinstance(coverage, dict) else None
        if not isinstance(coverage_docs, list):
            coverage_docs = []
        read_docs.extend(discover_vb_documents(project_root, config=config))
        if coverage_docs:
            read_docs.extend(discover_vb_documents(project_root))

        if target in read_docs:
            return False
        if target.exists():
            return target.is_file() and not any(doc.exists() and target.samefile(doc) for doc in read_docs)

        # Readers can miss a pending file behind a dangling link. Default
        # directories are searched for Markdown, default filenames are exact.
        search_dirs = [_DEFAULT_VB_DOC_DIR]
        if not requirement_docs:
            search_dirs.append("docs/requirements")
            for filename in ("docs/requirements.md", "REQUIREMENTS.md", "requirements.md"):
                if target == resolve_project_path(project_root, filename):
                    return False
        if target.match("*.md") and any(
            resolve_project_path(project_root, directory) in target.parents for directory in search_dirs
        ):
            return False
        return not any(
            target.is_relative_to(path)
            for entry in (*requirement_docs, *acceptance_docs, *coverage_docs)
            if (path := resolve_project_path(project_root, entry)) is not None
        )
    except Exception:
        return False


# RF4: resolution lives in codd.ai_invoke. The historical private name is kept
# because many modules (require, restore, propagator, fixer, planner, cli, ...)
# import it from here.
_resolve_ai_command = resolve_ai_command


def _load_dependency_documents(
    project_root: Path,
    dependencies: list[dict[str, Any]],
    document_node_paths: dict[str, Path],
    *,
    drafts: dict[str, str | None] | None = None,
) -> list[DependencyDocument]:
    documents: list[DependencyDocument] = []
    missing_node_ids: list[str] = []
    seen_node_ids: set[str] = set()

    for dependency in dependencies:
        node_id = dependency["id"]
        if node_id in seen_node_ids:
            continue
        seen_node_ids.add(node_id)

        rel_path = document_node_paths.get(node_id)
        if rel_path is None:
            missing_node_ids.append(node_id)
            continue

        file_path = project_root / rel_path
        if drafts is not None and rel_path.as_posix() in drafts:
            content = drafts[rel_path.as_posix()]
        else:
            content = file_path.read_text(encoding="utf-8") if file_path.exists() else None
        if content is None:
            raise ValueError(
                f"dependency document {node_id!r} maps to {rel_path.as_posix()}, but the file does not exist"
            )

        documents.append(
            DependencyDocument(
                node_id=node_id,
                path=rel_path,
                content=content,
            )
        )

    if missing_node_ids:
        raise ValueError(f"unable to resolve dependency document paths for: {', '.join(missing_node_ids)}")

    return documents


def _inject_lexicon(
    base_prompt: str, project_root: str | Path | None, *, lexicon: ProjectLexicon | None = None,
) -> str:
    """Prepend project lexicon context, using a supplied draft when available."""
    if lexicon is None and project_root is not None:
        from codd.lexicon import load_lexicon

        lexicon = load_lexicon(project_root)
    if lexicon is None:
        return base_prompt
    return lexicon.as_context_string() + "\n\n---\n\n" + base_prompt


def _inject_project_context(prompt: str, project_root: Path | None) -> str:
    prompt = _inject_lexicon(prompt, project_root)
    return with_requirement_appendix(prompt, project_root) if project_root is not None else prompt


def _generate_document_body(
    artifact: WaveArtifact,
    dependency_documents: list[DependencyDocument],
    conventions: list[dict[str, Any]],
    ai_command: str,
    project_root: Path | None = None,
    feedback: str | None = None,
    max_retries: int = DEFAULT_BODY_MAX_RETRIES,
    capabilities: ProjectCapabilities | None = None,
    project_language: str | None = None,
    layout_placement: str = "",
    behavior_contract: bool = False,
    validate_body: Callable[[str], None] | None = None,
    operation_flow_owner_elsewhere: bool = False,
    contract_is_required: Callable[[], bool] | None = None,
    test_environment_guidance: tuple[str, ...] = (),
    behavior_retry_feedback: Callable[[], str] | None = None,
    *, omit_verification_conditions: bool = False,
    include_dod_guidance: bool = True,
) -> str:
    """Generate one document body with a bounded validation-feedback retry loop.

    Output fluctuation (empty body, TODO scaffold, unstructured summary, meta
    commentary, missing Mermaid in detailed design) raises ``ValueError`` from
    sanitization/validation. Each retry feeds that error back to the model as
    review feedback. Infra failures (``AI command failed``) and exhausted
    retries propagate the original ``ValueError`` unchanged (backward compat).
    """

    current_feedback = feedback
    last_error: ValueError | None = None
    retry_limit = max(0, max_retries)
    for attempt in range(retry_limit + 1):
        required_contract = contract_is_required() if contract_is_required else False
        prompt = _build_generation_prompt(
            artifact, dependency_documents, conventions,
            feedback=current_feedback, capabilities=capabilities,
            project_language=project_language,
            layout_placement=layout_placement,
            behavior_contract=behavior_contract or required_contract,
            operation_flow_owner_elsewhere=operation_flow_owner_elsewhere,
            # A declaration in a generated body can make subsequent attempts strict.
            strict_operation_flow=required_contract,
            test_environment_guidance=test_environment_guidance,
            omit_verification_conditions=omit_verification_conditions,
            include_dod_guidance=include_dod_guidance,
        )
        prompt = _inject_project_context(prompt, project_root)
        try:
            body = _sanitize_generated_body(
                artifact.title,
                _invoke_ai_command(ai_command, prompt),
                output_path=artifact.output,
            )
            if validate_body:
                try:
                    validate_body(body)
                except MissingTestEnvironment as exc:
                    if attempt < retry_limit:
                        raise
                    _warn_missing_test_environment(exc)
            return body
        except ValueError as exc:
            if str(exc).startswith("AI command failed"):
                raise  # infra failure: retrying the same broken command cannot help
            if isinstance(exc, DesignConsistencyError) and not exc.retry_candidate:
                raise
            last_error = exc
            current_feedback = _combine_retry_feedback(feedback, exc)
            if behavior_retry_feedback and (behavior_contract or (contract_is_required and contract_is_required())):
                available = behavior_retry_feedback()
                if available and available not in current_feedback:
                    current_feedback += f"\n{available}"
    assert last_error is not None
    raise last_error


def _combine_retry_feedback(original_feedback: str | None, error: ValueError) -> str:
    """Merge the caller-provided feedback with the validation error for a retry."""

    retry_note = (
        "The previous generation attempt was REJECTED by CoDD output validation "
        f"with this error: {error}. "
        "Regenerate the COMPLETE document body and fix that problem: start directly "
        "with the document content, use the required `## ` section headings, and "
        "never emit meta commentary, TODO placeholders, or a summary of the document."
    )
    if original_feedback and original_feedback.strip():
        return f"{original_feedback.rstrip()}\n\n{retry_note}"
    return retry_note


def _is_test_code_output(output_path: str) -> bool:
    """Check if the output target is an executable test file (not a design doc)."""
    return output_path.endswith((
        '.spec.ts', '.test.ts', '.e2e.ts',
        '.spec.js', '.test.js', '.e2e.js',
        '.spec.py', '.test.py',
    ))


def _is_e2e_output(output_path: str) -> bool:
    """Check if the output target is an end-to-end test file (under ``tests/e2e/``)."""
    parts = PurePosixPath(output_path).parts
    return len(parts) >= 2 and parts[0] == "tests" and parts[1] == "e2e"


_WITHIN_REQUIREMENTS_GUIDANCE = (
    "Specify only what the requirements, recorded decisions and listed conventions state or necessarily imply. "
    "Do not add features, user-facing states, quality attributes, thresholds, failure handling or "
    "edge-case rules that they do not call for. Where realizing a requirement needs a choice they leave open, "
    "make the simplest choice and state it once. Keep the document's length in proportion to the requirements it covers."
)


def _required_artifact_scope_guidance(artifact: WaveArtifact) -> list[str]:
    if not artifact.required_artifact_scope:
        return []
    return [
        f"Saved scope for {artifact.required_artifact_id}:",
        yaml.safe_dump(
            artifact.required_artifact_scope, sort_keys=False, allow_unicode=True, width=float("inf"),
        ).rstrip(),
        "- Write only what this document holds within the catalog and project scopes, plus any explicitly assigned design responsibility.",
        "- Where an excluded topic matters, cite the owning document and specification id or section. Do not repeat its rules, tables, thresholds or wording.",
        "- Apply the required document structure and existing CoDD contracts within these ownership boundaries.",
    ]


def _build_generation_prompt(
    artifact: WaveArtifact,
    dependency_documents: list[DependencyDocument],
    conventions: list[dict[str, Any]],
    feedback: str | None = None,
    capabilities: ProjectCapabilities | None = None,
    project_language: str | None = None,
    layout_placement: str = "",
    behavior_contract: bool = False,
    operation_flow_owner_elsewhere: bool = False,
    strict_operation_flow: bool | None = None,
    test_environment_guidance: tuple[str, ...] = (),
    *, omit_verification_conditions: bool = False,
    include_dod_guidance: bool = True,
) -> str:
    if capabilities is None:
        capabilities = WEB_FALLBACK_CAPABILITIES
    if strict_operation_flow is None:
        strict_operation_flow = behavior_contract
    # Test code generation mode: output executable test code, not a Markdown document
    if _is_test_code_output(artifact.output):
        return _build_test_code_prompt(
            artifact,
            dependency_documents,
            conventions,
            feedback=feedback,
            capabilities=capabilities,
            project_language=project_language,
            layout_placement=layout_placement,
        )

    doc_type = _infer_doc_type(artifact.output)
    is_detailed_design = _is_detailed_design_output(artifact.output)
    if is_detailed_design:
        section_names = DETAILED_DESIGN_SECTIONS
    else:
        section_names = TYPE_SECTIONS.get(doc_type, TYPE_SECTIONS["document"])
    preferred_sections = ", ".join(section_names)
    required_section_headings = [f"## {index}. {name}" for index, name in enumerate(section_names, start=1)]

    lines = [
        f"You are writing a CoDD {doc_type} document.",
        f"Node ID: {artifact.node_id}",
        f"Title: {artifact.title}",
    ]
    if project_language:
        lines.append(
            f"This project's implementation language is {project_language}. Every file path, "
            f"build/package manifest, module/package layout, dependency-management tool, and "
            f"toolchain reference in this document MUST use {project_language} conventions "
            f"exclusively. Do not introduce file extensions, manifests, or tooling from any "
            f"other language, even as an example or fallback."
        )
        test_framework = resolve_test_framework_guidance(project_language)
        if test_framework is not None:
            lines.append(
                f"This project's test runner is {test_framework.name} — fixed by the project's "
                f"scaffold and verify command, and release-blocking ground truth for this document: "
                f"it is not a style preference and this document may not reinterpret or override it. "
                f"Any test-authoring guidance or example this document gives MUST target "
                f"{test_framework.name}'s own test-declaration API. Idiomatic example:\n"
                f"{test_framework.example.rstrip()}\n"
                f"If another convention discussed in this project concerns minimizing third-party "
                f"dependencies, that convention governs the RUNTIME dependencies of shipped code — "
                f"never the test runner. Do not cite it to justify a different test framework or a "
                f"language runtime's own built-in test module (e.g. Node's built-in `node:test`) "
                f"instead of {test_framework.name}: {test_framework.name} is what actually executes "
                f"when this project is verified, regardless of dependency-count philosophy."
            )
        # LAYOUT-PLACEMENT CONTRACT (2026-07-04): the harness-owned test-root /
        # source-root / scaffold-owned-config topology, pre-rendered from the SAME
        # LayoutProfile the scaffold + output-path fence read (passed in — no disk
        # I/O in this prompt builder). Same "scaffold fixes this, the document may
        # not reinterpret it" register as the framework guidance directly above.
        # Without it a design doc freelances a sibling test dir (``test/``) that the
        # fence later drops, and the declared 'test' deliverable reads as never
        # produced → hard StageError. Empty string for a stack with no resolved
        # layout (Go) or an unavailable project_root.
        if layout_placement:
            lines.append(layout_placement)
    lines += [
        "Use the dependency documents below as the primary context, synthesize them, and write a complete Markdown document body.",
        (
            "ABSOLUTE PROHIBITION: **Do not emit** YAML frontmatter, implementation notes, "
            "TODO placeholders, or any meta-commentary about the writing process "
            "(e.g. 'I'll write...', 'No existing file found...', 'Here is...', "
            "'Let me...', 'Now I have enough context...'). **Start directly with the document content.** "
            "Violating this instruction is a **CRITICAL ERROR** and breaks a release-blocking constraint."
        ),
    ]
    if artifact.required_artifact_scope:
        lines.append(
            "Treat requirements as the source of truth for the document scope and assigned responsibilities below. "
            "Follow the interpretation set by the owning design in your dependencies without turning alternative readings of one event into separate obligations. "
            "If the requirements, recorded decisions and owning design leave a choice to this document, state in its body the narrowest provisional decision preserving all explicit and necessarily implied conditions."
        )
    elif behavior_contract:
        lines.extend([
            "Treat requirements as the source of truth. Cover the requirements assigned to this document.",
            "Use dependencies for facts and existing decisions. Cite the relevant owning section and explain only how this document applies it.",
        ])
    else:
        lines.extend([
            "Treat requirement documents as the source of truth and reflect every feature, screen, workflow, API, integration, and operational rule they describe.",
            "Before finalizing, self-check that every capability and constraint mentioned in the depends_on documents is represented in the document body.",
        ])
    within_requirements = bool(artifact.required_artifact_scope or behavior_contract)
    if doc_type != "test" and within_requirements:
        lines.append(_WITHIN_REQUIREMENTS_GUIDANCE)
        if is_behavior_owner_document(artifact.output) and (
            artifact.behavior_owners or artifact.owns_operation_flow or artifact.owns_actor_facing
            or artifact.required_artifact_scope
        ):
            lines.append(_OWNED_OPERATION_GUIDANCE)
    lines.extend([
        _verification_guidance(omit_verification_conditions, doc_type),
        "Use concrete tool names, framework names, services, table names, endpoints, thresholds, counts, and timelines wherever applicable.",
        "Never use vague placeholders such as '推奨なし', '要検討', or 'TBD'.",
        f"Prefer a structure that covers: {preferred_sections}.",
        "After the title, immediately continue with section headings such as '## Overview' or '## 1. Overview'; do not acknowledge that you created the file.",
        "Do not write summary phrases like '`docs/...` を作成しました。', '本設計書は以下を網羅しています:', or '主な構成:'. Write the actual sections instead.",
    ])

    if is_detailed_design:
        lines.extend(
            [
                "This artifact lives under docs/detailed_design/ and must serve as a downstream-ready detailed design document.",
                "Use Mermaid diagrams when they clarify ownership, dependencies, sequences, states, CRUD boundaries, or module/component structure.",
                "Choose only the diagram types justified by the dependency documents; do not force every possible diagram.",
                "For every diagram, add concise prose that explains canonical ownership, reuse/import expectations, and implementation boundaries.",
                "If a shared type, module, or workflow should have a single owner, state that ownership explicitly to prevent reimplementation drift.",
                "Include at least one Mermaid diagram and at least three section headings in the final document body.",
            ]
        )

    if behavior_contract:
        lines.extend(["", CONTRACT_GUIDANCE])
        if is_canonical_vb_doc(artifact.node_id, artifact.output) or sum(
            is_behavior_owner_document(doc.path.as_posix()) for doc in dependency_documents
        ) >= 2:
            lines.append(
                "If one design promises an operation that another design's defined interface cannot express, "
                "report the actual conflict in `unresolved` between those two design paths. Anchor the report here "
                "without substituting the reporting document for either party. An omission alone is no conflict. "
                "Keep required coverage and never assign design edits to implementation or tests."
            )
        if not is_behavior_owner_document(artifact.output):
            lines.append("Emit owns: {}. This document applies or tests upstream specifications. VB ids are separate.")
        elif artifact.behavior_owners is not None:
            lines.append(f"Specification ids owned here (exact list): {list(artifact.behavior_owners)}")
            if artifact.behavior_owners:
                lines.append(
                    "- When the literal form of a runtime-generated value is incidental, name the step that produces "
                    "it and reuse its actual result in the prose and your own case `input` and `conditions` without "
                    "inventing a fixed input. Choose formats and examples compatible with upstream specifications "
                    "and valid examples. Keep specified values, formats, boundary cases and deliberately invalid inputs concrete."
                )
    reference_operation_flow = (
        behavior_contract and artifact.owns_operation_flow is False and operation_flow_owner_elsewhere
    )
    operation_model = []
    if artifact.required_artifact_scope:
        if artifact.owns_operation_flow:
            operation_model = build_operational_behavior_model_block(capabilities, include_actor_facing=False)
        if artifact.owns_actor_facing:
            operation_model.extend(_ACTOR_FACING_SURFACE_COPY_BLOCK)
    elif doc_type == "design" and not reference_operation_flow:
        operation_model = build_operational_behavior_model_block(capabilities)
    lines.extend(operation_model)
    dependency_texts = [
        (document, design_reader_text(document.content, preserve_behavior_anchors=True))
        for document in dependency_documents
    ]
    # A dependency can name the field even when the model block is absent.
    if strict_operation_flow and (
        any("`ui_pattern`" in line for line in operation_model)
        or any("`ui_pattern`" in text for _, text in dependency_texts)
    ):
        lines.append(
            f"When specifying `ui_pattern`, choose one of {ui_pattern_choices()}. "
            "Omit `ui_pattern` if none fits."
        )
    if behavior_contract and artifact.owns_operation_flow is True:
        lines.append("You own the assigned operational model. Emit operation_flow for the operations assigned here.")
        if capabilities.e2e_modality == "cli":
            lines.append(
                "Only for a required installed command, set `entry_point` to its exact bare public name and "
                "start `invocation` with that name. Use it as the `surface` of a successful case you own, or "
                "cite an earlier dependency's case via `case_ref`. If a later document owns the case, leave it "
                "there without a copy or forward reference. Keep other required launch forms distinct. "
                "For runtime-only launches use `invocation` alone. Never infer publication from the project name."
            )
            if layout_placement and (entry := render_console_entry_guidance(project_language)):
                lines.append(entry)
    elif reference_operation_flow:
        lines.append("Apply the operation_flow in its owning document. Cite its operation ids. Do not emit operation_flow here.")
        # The flow owner may be scheduled later. Only use a name supplied in
        # this prompt's design dependencies, including legacy metadata.
        if capabilities.e2e_modality == "cli" and artifact.behavior_owners:
            for doc, text in dependency_texts:
                if not is_behavior_owner_document(doc.path.as_posix()):
                    continue
                metadata = codd_block(parse_frontmatter(text).mapping, fallback_top_level=True) or {}
                if _public_entry_name(metadata.get("operation_flow")):
                    lines.append(
                        "For a successful installed-command case your specification owns, use the exact `entry_point` "
                        "from the upstream operation as its `surface`."
                    )
                    break

    lines.extend(
        [
            "",
            "Output contract:",
            "- Write the finished document body now, not a summary of what it would contain.",
            "- The first content line after the title must be the first required section heading below.",
            "- Use these section headings exactly once and in this order:",
        ]
    )
    lines.extend(required_section_headings)
    if is_detailed_design:
        lines.extend(
            [
                "- Under '## 2. Mermaid Diagrams', include at least one ```mermaid``` fenced block.",
                "- Use prose after each Mermaid block to explain ownership boundaries and implementation consequences.",
            ]
        )

    if doc_type == "test":
        guidance = _build_test_doc_block(
            capabilities,
            node_id=artifact.node_id,
            output_path=artifact.output,
            project_language=project_language,
            within_requirements=within_requirements,
        )
        if not include_dod_guidance:
            guidance.remove(_DOD_SCENARIO_GUIDANCE)
        lines.extend(guidance)
    lines.extend(test_environment_guidance)

    if doc_type == "operations":
        lines.extend(_build_operations_doc_block(capabilities))

    if conventions:
        lines.extend(["", "Non-negotiable conventions:"])
        if behavior_contract:
            verification_measure = "" if omit_verification_conditions else " and verification measure"
            lines.extend([
                "- These are release-blocking constraints.",
                f"- For each listed convention and invariant, give the local concrete design{verification_measure} "
                "or cite its owning section and explain the local consequence. Do not omit any listed item.",
            ])
        else:
            lines.extend([
                "- These are release-blocking constraints. Reflect them explicitly in the document body.",
                "- Explicitly state how the document complies with each convention and invariant listed below.",
                "- For security or access-control constraints, state the concrete controls in architecture, security, data, or workflow sections.",
                "- For legal/privacy constraints, add explicit compliance or data-handling requirements.",
                "- For SLA/performance constraints, include measurable thresholds in non-functional sections.",
            ])
        for index, convention in enumerate(conventions, start=1):
            targets = ", ".join(str(target) for target in convention.get("targets", []) if isinstance(target, str))
            reason = str(convention.get("reason") or "").strip() or "(no reason provided)"
            lines.append(f"{index}. Targets: {targets or '(no explicit targets)'}")
            lines.append(f"   Reason: {reason}")
        lines.append(
            "- Example reflections: tenant isolation in security/data model sections, auth requirements in access control, privacy rules in compliance, performance thresholds in non-functional requirements."
        )

    if artifact.required_artifact_scope:
        lines.extend(["", *_required_artifact_scope_guidance(artifact)])

    lines.extend(
        [
            "",
            "Dependency documents:",
        ]
    )

    for document, text in dependency_texts:
        lines.extend(
            [
                f"--- BEGIN DEPENDENCY {document.path.as_posix()} ({document.node_id}) ---",
                text.rstrip(),
                f"--- END DEPENDENCY {document.path.as_posix()} ---",
                "",
            ]
        )

    if feedback:
        lines.extend([
            "",
            "--- REVIEW FEEDBACK (from previous generation attempt) ---",
            "A reviewer found issues with a previous version of this document.",
            "You MUST address ALL of the following feedback in this generation:",
            feedback.rstrip(),
            "--- END REVIEW FEEDBACK ---",
            "",
        ])

    lines.extend(
        [
            "Final instruction: output the real Markdown document body now using the required section headings above. "
            "Do not describe the document. Do not announce completion. Do not provide a summary list.",
        ]
    )

    return "\n".join(lines).rstrip() + "\n"


def _build_test_code_prompt(
    artifact: WaveArtifact,
    dependency_documents: list[DependencyDocument],
    conventions: list[dict[str, Any]],
    feedback: str | None = None,
    capabilities: ProjectCapabilities | None = None,
    project_language: str | None = None,
    layout_placement: str = "",
) -> str:
    """Build a prompt that generates executable test code (not a Markdown document)."""
    from codd.implementer import _test_writing_guidance

    if capabilities is None:
        capabilities = WEB_FALLBACK_CAPABILITIES
    # Detect test framework from output filename. ``.py`` already maps to pytest,
    # so a Python HTTP-E2E artifact (``tests/e2e/test_*.py``) gets pytest guidance.
    ext = PurePosixPath(artifact.output).suffix
    if ext in ('.ts', '.js'):
        framework = "Playwright"
        lang = "TypeScript"
    else:
        framework = "pytest"
        lang = "Python"
    # Browser-E2E guidance (Playwright @cdp-only tagging, '@playwright/test'
    # imports) is only correct when the harness is actually the TS Playwright
    # browser harness. A Python project whose browser modality resolves to the
    # language-native ``pytest_http`` harness writes ``.py`` files and must NOT
    # receive Playwright-specific rules — gate ``is_browser_e2e`` on BOTH the
    # declared modality AND a TS/JS output extension so the deterministic harness
    # choice (:func:`codd.e2e_harness.resolve_e2e_harness`) governs.
    is_browser_e2e = capabilities.e2e_modality == "browser" and ext in ('.ts', '.js')
    # Python HTTP-E2E: a web (HTTP-surface) project whose harness resolves to
    # ``pytest_http`` and whose artifact is a ``.py`` E2E file. Such a file needs
    # live-server HTTP-E2E guidance (NOT the "no browser, no server" integration
    # fallback, which would forbid the server startup these tests require).
    harness = resolve_e2e_harness(
        project_language=project_language, capabilities=capabilities
    )
    is_python_http_e2e = (
        harness.runner == "pytest_http"
        and ext == ".py"
        and _is_e2e_output(artifact.output)
    )
    test_modality = "browser" if is_python_http_e2e else capabilities.e2e_modality

    conv_text = ""
    for c in conventions:
        targets = ", ".join(c.get("targets", []))
        reason = c.get("reason", "")
        conv_text += f"  - [{targets}]: {reason}\n"

    lines = [
        f"You are generating executable {framework} test code in {lang}.",
        f"Node ID: {artifact.node_id}",
        f"Title: {artifact.title}",
        f"Output file: {artifact.output}",
        "",
        "CRITICAL: Output ONLY executable test code. Do NOT output Markdown, frontmatter, design prose, or commentary.",
        "The output must be a valid, runnable test file that can be executed directly by the test runner.",
        "",
        "Conventions to enforce in tests:",
        conv_text,
        "",
    ]

    # LAYOUT-PLACEMENT CONTRACT (2026-07-04): the harness-owned test-root /
    # source-root / scaffold-owned-config topology, pre-rendered from the SAME
    # LayoutProfile the scaffold + output-path fence read. Even a test-code
    # artifact references sibling helper/source paths, so the same placement rules
    # keep it from freelancing an off-fence location. Empty for a stack with no
    # resolved layout (Go) or an unavailable project_root.
    if layout_placement:
        lines.extend([layout_placement, ""])

    lines.extend(_test_writing_guidance(
        test_modality,
        browser_automation=not is_python_http_e2e,
        implementation_guidance=ext == ".py" and test_modality == "browser",
    ).splitlines())

    if is_browser_e2e:
        lines.extend([
            "Test separation rules:",
            "- Tests that can run in CI (headless browser + test DB) must NOT be tagged.",
            "- Tests that require a deployed environment (VPS, staging) must be tagged with @cdp-only in the describe block name.",
            "  Example: test.describe('Deploy Smoke @cdp-only', () => { ... })",
            "- The Playwright config uses `grepInvert: /@cdp-only/` in CI to exclude deploy-only tests.",
            "- CI tests: login flow, redirect checks, route protection, role-based access.",
            "- CDP-only tests: visual layout checks, mobile viewport, deployed URL smoke tests.",
            "",
            "Server health assertion example:",
            "  expect(response.status()).toBeLessThan(500);",
            "  For browser tests after page.goto() or form submission, check response?.status() < 500 before asserting page content.",
            "- 5xx = server broke (unhandled exception, DB down). 4xx = business logic rejection (auth failure, not found). These are categorically different.",
            "",
            "Actor-facing surface/copy coverage (CRITICAL):",
            "- If dependency documents declare actor-facing surface/copy obligations, browser tests MUST assert the required visible labels/copy and MUST assert forbidden actions, links, or copy patterns are absent.",
            "- For role-specific surfaces, test the audience-specific wording and available navigation for that actor instead of only checking that the route returns 200.",
            "- Do not accept generic smoke assertions when the design declares concrete visible copy, role labels, or forbidden navigation.",
            "",
        ])
    elif is_python_http_e2e:
        lines.extend([
            "Python HTTP end-to-end rules (live server, no browser):",
            "- This is a Python web project E2E test. Write `pytest` tests that drive the application over HTTP against a live server. Do NOT use Playwright/Cypress, do NOT import '@playwright/test', and do NOT write any TypeScript/JavaScript.",
            "- Start the application under test (import/build the app, bind a loopback ephemeral port, wait-for-ready via a health probe) in a pytest fixture, hit it with a real HTTP client (`httpx`/`requests`/stdlib `urllib`/`http.client`) or the framework's live-server test client, and tear it down so NO background server process survives.",
            "- Cover positive flows, negative/permission-boundary flows, and persistence/readback (write -> read-back over HTTP).",
            "",
        ])
    elif capabilities.e2e_modality == "cli":
        lines.extend([
            "CLI end-to-end rules (no browser, no server):",
            "- This project has NO browser and NO web server. Do NOT use a browser, page objects, or HTTP server startup.",
            "- Cover positive runs, invalid-usage runs (assert the error message), and re-run/idempotency behavior.",
            "- Use an isolated temporary working directory per test.",
            "",
        ])
    elif test_modality == "none" or (
        test_modality == "browser"
        and not capabilities.user_interface
        and capabilities.network_surface == "none"
        and not capabilities.long_running_service
    ):
        lines.extend([
            "Integration test rules (no end-to-end UI/browser layer):",
            "- This project has no user-facing browser surface. Exercise the public API/functions and module boundaries directly; assert return values, raised errors, and persisted/observable state. Do NOT use a browser or start a web server.",
            "",
        ])

    lines.extend([
        "Verifiable-behavior traceability markers:",
        "- If a dependency test document declares verifiable-behavior ids (a traceability table whose first column is `VB-<id>`), annotate each test with a comment marker `codd: covers vb=<id>` for every behavior that test proves (`codd test audit` reconciles these markers).",
        "- Record a declared behavior that the project's test run cannot observe with an explicit `codd: blocked vb=<id> reason=<short_reason>` comment marker.",
        f"- {VB_TEST_EXECUTION_GUIDANCE}",
        f"- {VB_BLOCKER_SCOPE_GUIDANCE}",
        "",
    ])

    # Cut Condition B (framework-pluggable): the browser-e2e harness decision —
    # NOT a framework NAME — gates these codegen rules. ``framework == "Playwright"``
    # was an algebraically REDUNDANT conjunct: ``framework`` is the ext-derived
    # display string ("Playwright" iff ext in .ts/.js) and ``is_browser_e2e`` already
    # requires ext in .ts/.js, so ``framework == "Playwright" and is_browser_e2e``
    # is byte-identical to ``is_browser_e2e`` alone. Collapsed to the harness gate so
    # the generation core branches on NO framework name (the framework label survives
    # only as prompt-display content below).
    if is_browser_e2e:
        lines.extend([
            "Playwright-specific rules:",
            "- Import from '@playwright/test': test, expect, Page",
            "- Use page object for browser tests, NOT playwrightRequest for API tests.",
            "- For login forms: detect the actual form structure from dependency documents.",
            "  Look for input labels, button text, tab switching if the form has multiple modes.",
            "- Use getByRole, getByLabel, getByText for selectors (accessibility-first).",
            "- For redirects: use page.waitForURL() with regex pattern and reasonable timeout.",
            "- Use process.env.BASE_URL for the server URL.",
            "",
            "File header format:",
            f"// @generated-from: <dependency doc paths>",
            "// @generated-by: codd generate",
            "",
        ])

    lines.append("Use the following dependency documents as context for what to test:")
    lines.append("")
    for doc in dependency_documents:
        lines.append(f"--- {doc.node_id} ({doc.path.as_posix()}) ---")
        lines.append(design_prompt_excerpt(doc.content, 8000))
        lines.append("--- END ---")
        lines.append("")

    if feedback:
        lines.extend([
            "--- REVIEW FEEDBACK ---",
            feedback.rstrip(),
            "--- END REVIEW FEEDBACK ---",
            "",
        ])

    lines.append(f"Output the complete {lang} test file now. No markdown fences. No prose. Just code.")
    return "\n".join(lines).rstrip() + "\n"


def _is_detailed_design_output(output_path: str) -> bool:
    parts = PurePosixPath(output_path).parts
    return len(parts) >= 2 and parts[0] == "docs" and parts[1] == "detailed_design"


# RF4: invocation lives in codd.ai_invoke. The historical private names are
# kept as aliases — generator-internal call sites and downstream modules
# (fixer, ai_patch, propagator, require, restore, planner, implementer,
# assembler, ...) reference ``_invoke_ai_command`` by these names, and tests
# monkeypatch them to intercept generation.
_is_file_writing_agent = is_file_writing_agent
_invoke_file_writing_agent = invoke_file_writing_agent
_invoke_ai_command = invoke_ai


def _sanitize_generated_body(title: str, body: str, *, output_path: str | None = None) -> str:
    # For test code output, skip Markdown-specific sanitization
    if output_path and _is_test_code_output(output_path):
        cleaned = body.strip()
        if not cleaned:
            raise ValueError("AI command returned empty output")
        return cleaned + "\n"

    normalized = body.lstrip()
    if normalized.startswith("---"):
        match = re.match(r"^---\s*\n.*?\n---\s*\n?", normalized, re.DOTALL)
        if match:
            normalized = normalized[match.end():]

    normalized = _strip_meta_preamble(normalized)
    normalized = normalized.strip()
    if not normalized:
        raise ValueError("AI command returned empty output")
    if re.search(r"\bTODO\b", normalized):
        raise ValueError("AI command returned scaffold content containing TODO")
    if not normalized.startswith("# "):
        normalized = f"# {title}\n\n{normalized}"
    normalized = _normalize_title_heading_block(title, normalized)
    normalized = _normalize_section_headings(normalized)
    normalized = _collapse_blank_line_runs(normalized)
    _validate_generated_body(title, normalized, output_path=output_path)

    return normalized.rstrip() + "\n"


def _strip_meta_preamble(body: str) -> str:
    fenced = MARKDOWN_FENCE_RE.match(body)
    if fenced:
        body = fenced.group("body")

    lines = [line for line in body.splitlines() if not _is_meta_preamble_line(line)]
    _trim_outer_non_content_lines(lines)

    return "\n".join(lines)


def _is_meta_preamble_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    return any(pattern.match(stripped) for pattern in META_PREAMBLE_PATTERNS)


def _trim_outer_non_content_lines(lines: list[str]) -> None:
    while lines:
        stripped = lines[0].strip()
        if not stripped or stripped == "---":
            lines.pop(0)
            continue
        break

    while lines:
        stripped = lines[-1].strip()
        if not stripped or stripped == "---":
            lines.pop()
            continue
        break


def _collapse_blank_line_runs(body: str) -> str:
    lines = body.splitlines()
    collapsed: list[str] = []
    in_fence = False
    blank_run = 0

    for line in lines:
        if FENCE_LINE_RE.match(line.strip()):
            in_fence = not in_fence
            blank_run = 0
            collapsed.append(line)
            continue

        if not in_fence and not line.strip():
            blank_run += 1
            if blank_run > 1:
                continue
        else:
            blank_run = 0

        collapsed.append(line)

    return "\n".join(collapsed)


def _normalize_title_heading_block(title: str, body: str) -> str:
    lines = body.splitlines()
    if not lines:
        return body

    expected = re.sub(r"\s+", " ", title).strip().casefold()
    if _normalize_heading_text(lines[0]) != expected:
        return body

    retained: list[str] = [lines[0]]
    index = 1
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped or stripped == "---" or FENCE_LINE_RE.match(stripped):
            index += 1
            continue
        if _is_meta_preamble_line(lines[index]):
            index += 1
            continue
        if _normalize_heading_text(lines[index]) == expected:
            index += 1
            continue
        break

    if index < len(lines):
        retained.extend(["", *lines[index:]])

    return "\n".join(retained)


def _normalize_heading_text(line: str) -> str | None:
    match = TITLE_HEADING_RE.match(line)
    if not match:
        return None
    return re.sub(r"\s+", " ", match.group("title")).strip().casefold()


def _normalize_section_headings(body: str) -> str:
    """Promote or demote misleveled headings so ``## `` section headings exist.

    AI models sometimes emit ``###`` or bare ``#`` (non-title) headings instead
    of the required ``## `` level.  This function detects the mismatch and
    adjusts heading levels *outside* fenced code blocks.  Bold pseudo-headings
    (``**1. Name**``) are also promoted.

    If ``## `` headings already exist the body is returned unchanged.
    """
    if SECTION_HEADING_RE.search(body):
        return body

    lines = body.splitlines()
    has_title = bool(lines and TITLE_HEADING_RE.match(lines[0]))

    # Tally heading-like patterns (outside fences) to decide the strategy.
    h1_non_title = 0
    h3_count = 0
    bold_count = 0
    in_fence = False
    for idx, line in enumerate(lines):
        if FENCE_LINE_RE.match(line.strip()):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if idx == 0 and has_title:
            continue
        if H3_HEADING_RE.match(line):
            h3_count += 1
        elif H1_HEADING_RE.match(line):
            h1_non_title += 1
        elif BOLD_HEADING_RE.match(line):
            bold_count += 1

    if h3_count == 0 and h1_non_title == 0 and bold_count == 0:
        return body  # Nothing we can safely fix

    result: list[str] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if FENCE_LINE_RE.match(line.strip()):
            in_fence = not in_fence
            result.append(line)
            continue
        if in_fence:
            result.append(line)
            continue

        # Skip the title heading
        if idx == 0 and has_title:
            result.append(line)
            continue

        # Strategy: promote/demote to ##
        if h3_count > 0 and H3_HEADING_RE.match(line):
            result.append(re.sub(r"^###", "##", line))
        elif h1_non_title > 0 and H1_HEADING_RE.match(line) and not (idx == 0 and has_title):
            result.append(re.sub(r"^#\s+", "## ", line))
        elif bold_count > 0:
            m = BOLD_HEADING_RE.match(line)
            if m:
                result.append(f"## {m.group(1)}")
            else:
                result.append(line)
        else:
            result.append(line)

    return "\n".join(result)


def _validate_generated_body(title: str, body: str, *, output_path: str | None = None) -> None:
    body = strip_behavior_anchors(body)
    if not SECTION_HEADING_RE.search(body):
        raise ValueError(f"AI command returned unstructured summary for {title!r}; missing section headings")

    first_content_line = _first_content_line_after_title(body)
    if first_content_line and any(pattern.match(first_content_line) for pattern in META_PREAMBLE_PATTERNS):
        raise ValueError(f"AI command returned meta commentary instead of document content for {title!r}")

    if output_path and _is_detailed_design_output(output_path):
        if not MERMAID_FENCE_RE.search(body):
            raise ValueError(f"AI command returned detailed design without Mermaid diagrams for {title!r}")

    _validate_test_doc_vb_declaration(body, output_path=output_path)


def _validate_test_doc_vb_declaration(body: str, *, output_path: str | None) -> None:
    """Reject a reference-only test doc that mints a first-column ``VB-*`` table.

    Only the canonical VB document (``docs/test/test_strategy.md``) may declare
    VB ids. A non-canonical test doc (e.g. acceptance_criteria.md) that emits
    first-column ``VB-*`` rows would collide with the canonical registry and make
    100% coverage structurally impossible, so this raises ``ValueError`` —
    feeding deterministic feedback into the bounded generation-retry loop rather
    than relying on the prompt alone (defaults-must-not-flake). Non-test docs and
    the canonical doc are unaffected.
    """

    if not output_path or _infer_doc_type(output_path) != "test":
        return
    from codd.verifiable_behavior_audit import is_canonical_vb_doc, parse_vb_table

    if is_canonical_vb_doc(output_path=output_path):
        return
    declared = parse_vb_table(body)
    if not declared:
        return
    sample = ", ".join(sorted({behavior.vb_id for behavior in declared})[:5])
    raise ValueError(
        f"Non-canonical test document {output_path!r} declares first-column verifiable-behavior "
        f"id(s) ({sample}). Only docs/test/test_strategy.md may declare VB ids. Remove the "
        "first-column `VB-*` table from this document: use AC-*/requirement ids in the first "
        "column and reference the canonical VB ids (from docs/test/test_strategy.md) in a later "
        "column instead."
    )


def _first_content_line_after_title(body: str) -> str | None:
    lines = body.splitlines()
    start_index = 1 if lines and TITLE_HEADING_RE.match(lines[0]) else 0
    for line in lines[start_index:]:
        stripped = line.strip()
        if stripped:
            return stripped
    return None
