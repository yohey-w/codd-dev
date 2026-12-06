"""Extract deployment verification nodes and edges from project files."""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterable

import yaml

from codd.config import find_codd_dir, load_project_config
from codd.dag.metadata_access import collect_structured_entries
from codd.path_safety import iter_project_glob, resolve_project_path
from codd.deployment import (
    EDGE_EXECUTES_IN_ORDER,
    EDGE_PRODUCES_STATE,
    EDGE_REQUIRES_DEPLOYMENT_STEP,
    EDGE_VERIFIED_BY,
    DeploymentDocNode,
    RuntimeStateKind,
    RuntimeStateNode,
    VerificationKind,
    VerificationTestNode,
)
from codd.frontmatter import (
    as_list as _as_list,
    codd_block,
    split_frontmatter as _split_frontmatter,
)
from codd.operation_flow import body_with_operation_flow


MARKDOWN_H2_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
URL_PATH_RE = re.compile(r"(?<![:\w])/[A-Za-z0-9_./{}:-]+")

DEPLOYMENT_DOC_PATTERNS = ("DEPLOYMENT.md", "DEPLOY.md", "docs/deploy/*.md")
SMOKE_TEST_PATTERNS = (
    "tests/smoke/*.test.ts",
    "tests/smoke/*.spec.ts",
    "tests/smoke/*.e2e.ts",
    "tests/smoke/*.sh",
)
# All globs are kept: Playwright's convention is ``*.spec.ts``, a CLI
# (vitest/jest) e2e is commonly ``*.test.ts``, and ``*.e2e.ts`` is the explicit
# e2e naming convention codex emits unprompted. The ``test_*.py``/``*_test.py``
# globs discover Python HTTP e2e tests (pytest convention) emitted by the
# language-aware web harness (:mod:`codd.e2e_harness`) for Python projects;
# bare ``tests/e2e/*.py`` is intentionally NOT a pattern (it would wrongly grab
# ``__init__.py`` / helper modules). Routing to the right RUNNER happens in
# :func:`_verification_template_ref` (by extension + ``e2e_modality``); discovery
# must see every shape so a generated e2e test is not silently dropped (an
# undiscovered e2e means the verify stage never RUNS it).
E2E_TEST_PATTERNS = (
    "tests/e2e/*.spec.ts",
    "tests/e2e/*.test.ts",
    "tests/e2e/*.e2e.ts",
    "tests/e2e/test_*.py",
    "tests/e2e/*_test.py",
)
RUNTIME_CAPABILITY_INFERENCE_DEFAULTS = Path(__file__).parent / "defaults" / "runtime_capability_inference.yaml"

DEPLOYMENT_SECTION_IMPL_PATTERNS: dict[str, tuple[str, ...]] = {
    "migrate": ("prisma/migrations/**/*", "schema.prisma", "**/migrations/**/*.sql"),
    "seed": ("prisma/seed.ts", "prisma/seed.js", "scripts/seed.ts", "scripts/seed.js"),
    "build": ("Dockerfile", "Containerfile", "package.json"),
    "start": (
        "main.ts", "main.js", "server.ts", "server.js",
        "app.ts", "app.js", "index.ts", "index.js",
        "src/main.ts", "src/main.js", "src/server.ts", "src/server.js",
    ),
}


def extract_deployment_nodes(project_root: Path, codd_config: dict[str, Any] | None = None) -> dict[str, list]:
    """Extract deployment document, runtime state, and verification test nodes."""

    root = Path(project_root).resolve()
    config = codd_config if codd_config is not None else _load_project_config_or_empty(root)
    deployment_docs = extract_deployment_docs(root, config)
    design_docs = _load_design_doc_records(root, config)
    runtime_states = extract_runtime_states(root, deployment_docs, design_docs, config)
    verification_tests = extract_verification_tests(root, config, design_docs)
    return {
        "deployment_docs": deployment_docs,
        "runtime_states": runtime_states,
        "verification_tests": verification_tests,
    }


def _resolve_capabilities(project_root: Path, config: dict[str, Any]):
    """Resolve the project's :class:`ProjectCapabilities` from its declared type.

    The ``required_artifacts.project_type`` (or ``project.type``) key in
    ``codd.yaml`` selects a capability profile; an unset/unknown type resolves to
    the conservative ``generic`` baseline. Used to gate web/DB runtime injections
    (#5) and to route e2e tests to the right runner (#3) by project MODALITY
    rather than by file extension alone.
    """
    from codd.project_types import (
        GENERIC_PROJECT_TYPE,
        load_capabilities,
        resolve_project_type,
    )

    configured = ""
    required = config.get("required_artifacts")
    if isinstance(required, dict):
        configured = str(required.get("project_type") or "").strip().lower()
    if not configured:
        project = config.get("project")
        if isinstance(project, dict):
            configured = str(project.get("type") or "").strip().lower()

    resolved, _reason = resolve_project_type(configured or None, None, project_root)
    if resolved == "custom":
        resolved = GENERIC_PROJECT_TYPE
    return load_capabilities(resolved, project_root)


def _explicit_e2e_modality(project_root: Path, config: dict[str, Any]) -> str | None:
    """Return the e2e modality ONLY when a project_type is explicitly declared.

    Returns ``None`` when no ``required_artifacts.project_type`` /
    ``project.type`` is configured, so callers fall back to LEGACY behaviour
    (extension-based routing — ``*.ts`` → playwright). This is the seam that
    keeps existing non-web/no-config builds byte-for-byte compatible while a
    project that DECLARES itself ``cli`` gets routed to the vitest runner. An
    explicit ``deployment.e2e_modality`` in ``codd.yaml`` always wins.
    """
    deployment = config.get("deployment")
    if isinstance(deployment, dict):
        override = deployment.get("e2e_modality")
        if isinstance(override, str) and override.strip():
            return override.strip().lower()

    configured = ""
    required = config.get("required_artifacts")
    if isinstance(required, dict):
        configured = str(required.get("project_type") or "").strip().lower()
    if not configured:
        project = config.get("project")
        if isinstance(project, dict):
            configured = str(project.get("type") or "").strip().lower()
    if not configured:
        return None
    capabilities = _resolve_capabilities(project_root, config)
    # ENVELOPE ALIGNMENT (K3): downgrade to the EFFECTIVE modality so a pure library
    # (the CLI-backing runnable-entrypoint surface excluded) selects the non-CLI
    # verification template rather than a CLI one. Resolve the profile from config;
    # fail-safe to the loaded modality on any error.
    try:
        from codd.project_types import effective_e2e_modality, resolve_layout_profile

        project = config.get("project") if isinstance(config.get("project"), dict) else {}
        scan = config.get("scan") if isinstance(config.get("scan"), dict) else {}
        profile = resolve_layout_profile(
            language=project.get("language") if isinstance(project, dict) else None,
            project_name=project.get("name") if isinstance(project, dict) else None,
            source_dirs=scan.get("source_dirs") if isinstance(scan, dict) else None,
            test_dirs=scan.get("test_dirs") if isinstance(scan, dict) else None,
            config=config,
            project_root=project_root,
        )
        return effective_e2e_modality(capabilities, profile)
    except Exception:  # noqa: BLE001 — an undecidable profile keeps the loaded modality.
        return capabilities.e2e_modality


def extract_deployment_docs(
    project_root: Path,
    codd_config: dict[str, Any] | None = None,
) -> list[DeploymentDocNode]:
    """Extract deployment documents from Markdown files and deploy.yaml."""

    root = Path(project_root).resolve()
    config = codd_config if codd_config is not None else _load_project_config_or_empty(root)
    deployment_config = _deployment_config(config)

    configured_documents = _configured_document_paths(deployment_config)
    if configured_documents:
        # Root-jail: a configured document path may be absolute; one resolving
        # outside the project root must not be read (path-escape leak). Drop it.
        markdown_paths = [
            path
            for document in configured_documents
            if (path := _jailed_project_path(root, document)) is not None
        ]
    else:
        markdown_paths = _glob_paths(root, DEPLOYMENT_DOC_PATTERNS)

    nodes: dict[str, DeploymentDocNode] = {}
    for path in sorted(_existing_files(markdown_paths), key=lambda item: _relative_id(item, root)):
        frontmatter, body = _split_frontmatter(path.read_text(encoding="utf-8", errors="ignore"))
        rel_path = _relative_id(path, root)
        nodes[rel_path] = DeploymentDocNode(
            path=rel_path,
            sections=_extract_markdown_sections(body),
            deploy_target_ref=_frontmatter_target_ref(frontmatter),
            depends_on=_as_str_list(_frontmatter_value(frontmatter, "depends_on")),
        )

    for path in _deploy_yaml_candidates(root):
        if not path.is_file():
            continue
        rel_path = _relative_id(path, root)
        payload = _read_yaml_mapping(path)
        nodes[rel_path] = DeploymentDocNode(
            path=rel_path,
            sections=_deploy_yaml_sections(payload),
            deploy_target_ref=_deploy_yaml_target_ref(payload),
            depends_on=_as_str_list(payload.get("depends_on")),
        )

    return [nodes[key] for key in sorted(nodes)]


def extract_runtime_states(
    project_root: Path,
    deployment_docs: list[DeploymentDocNode],
    design_docs: list,
    codd_config: dict[str, Any] | None = None,
) -> list[RuntimeStateNode]:
    """Infer runtime states from deployment sections and design acceptance criteria."""

    root = Path(project_root).resolve()
    config = codd_config if codd_config is not None else _load_project_config_or_empty(root)
    capabilities_provided = _infer_project_capabilities(root, config)
    states: dict[str, RuntimeStateNode] = {}
    for deployment_doc in deployment_docs:
        for section in deployment_doc.sections:
            kind_target = _runtime_state_for_section(section)
            if kind_target is None:
                continue
            kind, target, command = kind_target
            _add_runtime_state(
                states,
                RuntimeStateNode(
                    identifier=f"runtime:{kind.value}:{_slug(target)}",
                    kind=kind,
                    target=target,
                    expected_value=True,
                    actual_check_command=command,
                    capabilities_provided=capabilities_provided,
                ),
            )

    # #5 — gate the web/DB runtime injection by project capability. A design
    # mention of "user/login/ログイン" injected a ``runtime:db_seed:users`` state
    # for EVERY project — even a CLI converter whose "user" is the operator, not
    # a DB row — saddling a non-web build with a web runtime requirement it can
    # never satisfy. We now SUPPRESS the injection ONLY for a project that
    # EXPLICITLY declares a non-web/non-DB modality (e.g. ``project_type: cli``
    # → network_surface="none", no UI). A project that does NOT declare a type
    # keeps the LEGACY injection (backward compatible). An explicit
    # ``deployment.infer_db_seed_from_criteria`` overrides in either direction.
    if _db_seed_injection_allowed(root, config):
        for design_doc in _iter_design_docs(design_docs):
            criteria = design_doc["criteria"]
            if _mentions_any(criteria, ("login", "user", "ログイン")):
                _add_runtime_state(
                    states,
                    RuntimeStateNode(
                        identifier="runtime:db_seed:users",
                        kind=RuntimeStateKind.DB_SEED,
                        target="users",
                        expected_value={"rows": ">=1"},
                        actual_check_command="seed users table",
                    ),
                )

    return [states[key] for key in sorted(states)]


#: Project types for which the criteria-driven ``runtime:db_seed:users`` WEB/DB
#: heuristic stays enabled WITHOUT an explicit declaration. ``web`` legitimately
#: has the users/login modality; ``generic`` carries no build markers (a script
#: app that might be web), so it keeps the legacy injection. Every OTHER detected
#: type is a typed non-web project by default (``cpp_embedded``/``java``/
#: ``csharp``/``rust``/… — Guava, Newtonsoft, LevelDB) and is gated OUT, so the web
#: heuristic is never synthesized into a non-web library. Generic — keyed on the
#: detected type (registry DATA), not a per-OSS special-case.
_DB_SEED_HEURISTIC_DEFAULT_TYPES = frozenset({"web", "generic"})


def _db_seed_injection_allowed(project_root: Path, config: dict[str, Any]) -> bool:
    """Whether the criteria-driven ``runtime:db_seed:users`` node may be injected.

    The injection is a WEB/DB heuristic (assumes a users table + login). It is
    ALLOWED when:

    * a ``project_type`` is EXPLICITLY declared and is web-ish (has a UI or a
      non-``none`` network surface); OR
    * no type is declared but the DETECTED type is web-or-ambiguous (``web`` /
      ``generic`` — see ``_DB_SEED_HEURISTIC_DEFAULT_TYPES``).

    It is SUPPRESSED for any explicitly-declared non-web modality (pure CLI /
    library) AND for any DETECTED typed non-web project (C++/Java/C#/Rust/… libs),
    so the heuristic never pollutes a non-web codebase. An explicit
    ``deployment.infer_db_seed_from_criteria: true|false`` overrides either way.
    """
    deployment = config.get("deployment")
    if isinstance(deployment, dict):
        override = deployment.get("infer_db_seed_from_criteria")
        if isinstance(override, bool):
            return override

    configured = ""
    required = config.get("required_artifacts")
    if isinstance(required, dict):
        configured = str(required.get("project_type") or "").strip().lower()
    if not configured:
        project = config.get("project")
        if isinstance(project, dict):
            configured = str(project.get("type") or "").strip().lower()

    if not configured:
        # No declared type → DETECT it from build markers and gate the WEB
        # heuristic to web-or-ambiguous types (so a typed non-web lib is excluded
        # even without an explicit declaration). This is the PRECISION fix.
        from codd.dag.builder import _detect_project_type

        detected = _detect_project_type(Path(project_root)).strip().lower()
        return detected in _DB_SEED_HEURISTIC_DEFAULT_TYPES

    capabilities = _resolve_capabilities(project_root, config)
    web_ish = bool(
        getattr(capabilities, "user_interface", False)
        or str(getattr(capabilities, "network_surface", "none")).strip().lower() != "none"
    )
    return web_ish


def infer_capabilities_provided(deploy_yaml: dict[str, Any], codd_yaml: dict[str, Any]) -> list[str]:
    """Infer runtime capabilities from declarative project rules."""

    facts = _deploy_capability_facts(deploy_yaml)
    capabilities: list[str] = []
    for rule in _runtime_capability_inference_rules(codd_yaml):
        if _capability_rule_matches(rule, facts):
            capabilities.extend(_as_str_list(rule.get("capabilities")))
    return _dedupe_strings(capabilities)


def extract_verification_tests(
    project_root: Path,
    codd_config: dict[str, Any] | None = None,
    design_docs: list | dict | None = None,
) -> list[VerificationTestNode]:
    """Extract smoke and E2E verification tests."""

    root = Path(project_root).resolve()
    config = codd_config if codd_config is not None else _load_project_config_or_empty(root)
    e2e_modality = _explicit_e2e_modality(root, config)
    tests: dict[str, VerificationTestNode] = {}
    for path in _glob_paths(root, SMOKE_TEST_PATTERNS):
        _add_verification_test(tests, root, path, VerificationKind.SMOKE, e2e_modality=e2e_modality)
    for path in _glob_paths(root, E2E_TEST_PATTERNS):
        _add_verification_test(tests, root, path, VerificationKind.E2E, e2e_modality=e2e_modality)

    e2e_spec = root / "e2e-spec.md"
    if e2e_spec.is_file():
        rel_path = _relative_id(e2e_spec, root)
        tests[f"verification:e2e:{rel_path}"] = VerificationTestNode(
            identifier=f"verification:e2e:{rel_path}",
            kind=VerificationKind.E2E,
            target="acceptance_criteria",
            verification_template_ref="document",
            expected_outcome={"source": rel_path},
        )

    if _has_cdp_browser_template(config):
        records = design_docs if design_docs is not None else _load_design_doc_records(root, config)
        _add_cdp_browser_journey_tests(tests, records)

    return [tests[key] for key in sorted(tests)]


_DEPLOYMENT_BINDINGS_CACHE: list[dict[str, Any]] | None = None


def load_deployment_bindings() -> list[dict[str, Any]]:
    """Load impl_pattern → runtime_state bindings from codd_plugins/stack_map.yaml.

    Returns a list of dicts with normalized keys (compiled `impl_re`,
    `runtime_state_kind`, `runtime_state_target`). The mapping itself lives
    in the plug-in YAML so CoDD core stays free of stack-specific filenames.
    """
    global _DEPLOYMENT_BINDINGS_CACHE
    if _DEPLOYMENT_BINDINGS_CACHE is not None:
        return _DEPLOYMENT_BINDINGS_CACHE

    candidates = [
        Path(__file__).resolve().parents[2] / "codd_plugins" / "stack_map.yaml",
        Path.cwd() / "codd_plugins" / "stack_map.yaml",
    ]
    payload: dict[str, Any] | None = None
    for candidate in candidates:
        if candidate.is_file():
            payload = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            break

    bindings: list[dict[str, Any]] = []
    raw_bindings = (payload or {}).get("deployment_bindings", [])
    if isinstance(raw_bindings, list):
        for entry in raw_bindings:
            if not isinstance(entry, dict):
                continue
            pattern = str(entry.get("impl_pattern", "")).strip()
            kind_str = str(entry.get("runtime_state_kind", "")).strip()
            target = str(entry.get("runtime_state_target", "")).strip()
            if not pattern or not kind_str or not target:
                continue
            try:
                kind = RuntimeStateKind(kind_str)
            except ValueError:
                continue
            try:
                impl_re = re.compile(pattern)
            except re.error:
                continue
            bindings.append({
                "impl_re": impl_re,
                "runtime_state_kind": kind,
                "runtime_state_target": target,
            })
    _DEPLOYMENT_BINDINGS_CACHE = bindings
    return bindings


def reset_deployment_bindings_cache() -> None:
    """Clear the cached bindings (used by tests)."""
    global _DEPLOYMENT_BINDINGS_CACHE
    _DEPLOYMENT_BINDINGS_CACHE = None


def auto_runtime_states_for_impl(impl_paths: list[Path], project_root: Path) -> list[RuntimeStateNode]:
    """Generate runtime_state nodes for auto-discovered impl artifacts.

    For each impl path, the first matching deployment binding produces one
    RuntimeStateNode keyed `runtime:<kind>:<target>`. Duplicates (same
    identifier) are coalesced.
    """
    bindings = load_deployment_bindings()
    if not bindings:
        return []
    seen: dict[str, RuntimeStateNode] = {}
    root = Path(project_root)
    for path in impl_paths:
        rel = path.relative_to(root).as_posix() if path.is_absolute() else str(path)
        for binding in bindings:
            if not binding["impl_re"].search(rel):
                continue
            target = binding["runtime_state_target"]
            kind = binding["runtime_state_kind"]
            identifier = f"runtime:{kind.value}:{target}"
            if identifier in seen:
                break
            seen[identifier] = RuntimeStateNode(
                identifier=identifier,
                kind=kind,
                target=target,
                expected_value=None,
                actual_check_command=None,
                capabilities_provided=[],
            )
            break
    return list(seen.values())


def discover_deployment_impl_candidates(
    project_root: Path,
    deployment_docs: list[DeploymentDocNode],
) -> list[Path]:
    """Return existing standard impl artifacts referenced by deployment doc sections.

    Walks each deployment document's sections and matches keywords against
    DEPLOYMENT_SECTION_IMPL_PATTERNS, then keeps the patterns that resolve to a
    real file under ``project_root``. The mapping itself stays inside the
    deployment plug-in so DAG core code can remain free of stack-specific
    filenames; this helper just runs an existence check.
    """

    root = Path(project_root)
    seen: dict[str, Path] = {}
    for doc in deployment_docs:
        for section in doc.sections or []:
            normalized = str(section).lower()
            for keyword, patterns in DEPLOYMENT_SECTION_IMPL_PATTERNS.items():
                if keyword not in normalized:
                    continue
                for pattern in patterns:
                    for path in root.glob(pattern):
                        if not path.is_file():
                            continue
                        rel = path.relative_to(root).as_posix()
                        if rel not in seen:
                            seen[rel] = path
    return list(seen.values())


def infer_deployment_edges(
    project_root: Path,
    deployment_docs: list[DeploymentDocNode],
    runtime_states: list[RuntimeStateNode],
    verification_tests: list[VerificationTestNode],
    impl_files: list,
    design_docs: list | dict | None = None,
) -> list[tuple[str, str, str, dict[str, Any]]]:
    """Infer deployment verification edges.

    Returns:
        ``(from_id, to_id, edge_kind, attributes)`` tuples.
    """

    _ = project_root
    edges: list[tuple[str, str, str, dict[str, Any]]] = []
    impl_ids = [_impl_file_id(impl_file) for impl_file in _iter_impl_files(impl_files)]
    impl_ids = [impl_id for impl_id in impl_ids if impl_id]

    for deployment_doc in deployment_docs:
        for dependency in deployment_doc.depends_on:
            edges.append(
                (
                    _normalize_output_path(dependency),
                    deployment_doc.path,
                    EDGE_REQUIRES_DEPLOYMENT_STEP,
                    {"source": "deployment_frontmatter"},
                )
            )

    for design_doc in _iter_design_docs(design_docs or []):
        keywords = _deployment_keywords(design_doc["criteria"])
        if not keywords:
            continue
        for deployment_doc in deployment_docs:
            if not deployment_doc.sections or keywords.intersection(_deployment_keywords(" ".join(deployment_doc.sections))):
                edges.append(
                    (
                        design_doc["id"],
                        deployment_doc.path,
                        EDGE_REQUIRES_DEPLOYMENT_STEP,
                        {"source": "acceptance_criteria", "keywords": sorted(keywords)},
                    )
                )

    for deployment_doc in deployment_docs:
        for order, section in enumerate(deployment_doc.sections, start=1):
            for impl_id in _matching_impl_files(section, impl_ids):
                edges.append(
                    (
                        deployment_doc.path,
                        impl_id,
                        EDGE_EXECUTES_IN_ORDER,
                        {"order": order, "section": section},
                    )
                )

    for impl_id in impl_ids:
        produced_kind = _runtime_kind_for_impl(impl_id)
        if produced_kind is None:
            continue
        for runtime_state in runtime_states:
            if runtime_state.kind is produced_kind:
                edges.append(
                    (
                        impl_id,
                        runtime_state.identifier,
                        EDGE_PRODUCES_STATE,
                        {"source": "impl_path"},
                    )
                )

    runtime_state_ids = {rs.identifier for rs in runtime_states}
    for verification_test in verification_tests:
        for state_id in verification_test.verified_by:
            if state_id in runtime_state_ids:
                edges.append(
                    (
                        state_id,
                        verification_test.identifier,
                        EDGE_VERIFIED_BY,
                        {"source": "sidecar_declaration"},
                    )
                )

    for runtime_state in runtime_states:
        for verification_test in verification_tests:
            if _verification_matches_runtime(runtime_state, verification_test):
                edges.append(
                    (
                        runtime_state.identifier,
                        verification_test.identifier,
                        EDGE_VERIFIED_BY,
                        {"source": "target_match"},
                    )
                )

    return _dedupe_edges(edges)


def deployment_doc_attributes(node: DeploymentDocNode) -> dict[str, Any]:
    """Return DAG node attributes for a deployment document."""

    return asdict(node)


def runtime_state_attributes(node: RuntimeStateNode) -> dict[str, Any]:
    """Return JSON-serializable DAG node attributes for a runtime state."""

    payload = asdict(node)
    payload["kind"] = node.kind.value
    payload["capabilities_provided"] = _dedupe_strings(_as_str_list(payload.get("capabilities_provided")))
    return payload


def _infer_project_capabilities(project_root: Path, config: dict[str, Any]) -> list[str]:
    capabilities: list[str] = []
    for path in _deploy_yaml_candidates(project_root):
        if path.is_file():
            capabilities.extend(infer_capabilities_provided(_read_yaml_mapping(path), config))
    return _dedupe_strings(capabilities)


def _runtime_capability_inference_rules(config: dict[str, Any]) -> list[dict[str, Any]]:
    coherence = config.get("coherence")
    override = coherence.get("runtime_capability_inference") if isinstance(coherence, dict) else None
    if override is not None:
        return _coerce_inference_rules(override)
    return _coerce_inference_rules(_read_yaml_mapping(RUNTIME_CAPABILITY_INFERENCE_DEFAULTS))


def _coerce_inference_rules(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        rules = payload.get("inference_rules")
    else:
        rules = payload
    if not isinstance(rules, list):
        return []
    return [rule for rule in rules if isinstance(rule, dict)]


def _deploy_capability_facts(deploy_yaml: dict[str, Any]) -> dict[str, set[str]]:
    target_types: set[str] = set()
    healthcheck_urls: set[str] = set()

    targets = _deploy_target_mappings(deploy_yaml)
    for target in targets:
        _add_text_fact(target_types, target.get("type"))
        healthcheck = target.get("healthcheck")
        if isinstance(healthcheck, dict):
            _add_text_fact(healthcheck_urls, healthcheck.get("url"))
        _add_text_fact(healthcheck_urls, target.get("url"))

    _add_text_fact(target_types, deploy_yaml.get("type"))
    healthcheck = deploy_yaml.get("healthcheck")
    if isinstance(healthcheck, dict):
        _add_text_fact(healthcheck_urls, healthcheck.get("url"))
    _add_text_fact(healthcheck_urls, deploy_yaml.get("url"))
    return {"target_types": target_types, "healthcheck_urls": healthcheck_urls}


def _deploy_target_mappings(deploy_yaml: dict[str, Any]) -> list[dict[str, Any]]:
    targets = deploy_yaml.get("targets")
    if isinstance(targets, dict):
        return [target for target in targets.values() if isinstance(target, dict)]

    target = deploy_yaml.get("target")
    if isinstance(target, dict):
        return [target]
    return []


def _capability_rule_matches(rule: dict[str, Any], facts: dict[str, set[str]]) -> bool:
    matched = False

    target_type = rule.get("target_type")
    if isinstance(target_type, str):
        matched = True
        if target_type not in facts["target_types"]:
            return False

    url_prefix = rule.get("healthcheck_url_prefix")
    if isinstance(url_prefix, str):
        matched = True
        if not any(url.startswith(url_prefix) for url in facts["healthcheck_urls"]):
            return False

    return matched


def _add_text_fact(target: set[str], value: Any) -> None:
    if isinstance(value, str) and value.strip():
        target.add(value.strip())


def verification_test_attributes(node: VerificationTestNode) -> dict[str, Any]:
    """Return JSON-serializable DAG node attributes for a verification test."""

    payload = asdict(node)
    payload["kind"] = node.kind.value
    payload["template_ref"] = node.verification_template_ref
    if isinstance(node.expected_outcome, dict):
        journey_name = node.expected_outcome.get("journey_name")
        if isinstance(journey_name, str) and journey_name:
            payload["journey_name"] = journey_name
    # Pass sidecar declarations through unchanged so checks (C9 environment
    # coverage, etc.) can inspect them via the node's attributes mapping.
    payload["verified_by"] = list(node.verified_by)
    payload["axis_matrix"] = list(node.axis_matrix)
    return payload


def _add_runtime_state(states: dict[str, RuntimeStateNode], state: RuntimeStateNode) -> None:
    states.setdefault(state.identifier, state)


def _add_verification_test(
    tests: dict[str, VerificationTestNode],
    project_root: Path,
    path: Path,
    kind: VerificationKind,
    *,
    e2e_modality: str | None = None,
) -> None:
    if not path.is_file():
        return
    rel_path = _relative_id(path, project_root)
    identifier = f"verification:{kind.value}:{rel_path}"
    sidecar = _load_verification_sidecar(path)
    tests[identifier] = VerificationTestNode(
        identifier=identifier,
        kind=kind,
        target=_verification_target(path),
        verification_template_ref=_verification_template_ref(path, e2e_modality=e2e_modality),
        expected_outcome={"source": rel_path},
        verified_by=sidecar.get("verified_by", []),
        axis_matrix=sidecar.get("axis_matrix", []),
    )


def _load_verification_sidecar(test_path: Path) -> dict[str, Any]:
    """Load opt-in YAML sidecar for a verification test.

    The sidecar lives next to the test file as ``<test_path>.codd.yaml`` and
    declares CoDD metadata that cannot be expressed inside the test file's
    own source language (e.g. TypeScript .spec.ts files). Recognised keys:

    * ``verified_by`` — list of runtime_state identifiers this test verifies
    * ``axis_matrix`` — list of {journey, axis_type, variant_id} declarations
    """

    sidecar_path = test_path.with_suffix(test_path.suffix + ".codd.yaml")
    if not sidecar_path.is_file():
        return {}
    try:
        payload = yaml.safe_load(sidecar_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        return {}
    if not isinstance(payload, dict):
        return {}
    result: dict[str, Any] = {}
    raw_verified_by = payload.get("verified_by")
    if isinstance(raw_verified_by, list):
        result["verified_by"] = [
            str(item).strip()
            for item in raw_verified_by
            if isinstance(item, str) and item.strip()
        ]
    raw_axis_matrix = payload.get("axis_matrix")
    if isinstance(raw_axis_matrix, list):
        result["axis_matrix"] = [
            entry for entry in raw_axis_matrix if isinstance(entry, dict)
        ]
    return result


def _add_cdp_browser_journey_tests(
    tests: dict[str, VerificationTestNode],
    design_docs: list | dict,
) -> None:
    for source_id, journey in _iter_design_doc_user_journeys(design_docs):
        journey_name = _journey_name(journey)
        if not journey_name:
            continue
        identifier = _unique_verification_identifier(tests, f"verification:cdp_browser:{journey_name}", source_id)
        tests[identifier] = VerificationTestNode(
            identifier=identifier,
            kind=VerificationKind.E2E,
            target=_verification_target_for_journey(journey, journey_name),
            verification_template_ref=_verification_template_ref(Path(journey_name), cdp_browser_journey=True),
            expected_outcome={
                "source": source_id,
                "journey_name": journey_name,
                "journey": journey,
            },
        )


def _deployment_config(config: dict[str, Any]) -> dict[str, Any]:
    deployment = config.get("deployment", {})
    return deployment if isinstance(deployment, dict) else {}


def _configured_document_paths(deployment_config: dict[str, Any]) -> list[str]:
    documents = deployment_config.get("documents")
    paths: list[str] = []
    for item in _as_list(documents):
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict):
            value = item.get("path") or item.get("file")
            if isinstance(value, str):
                paths.append(value)
    return paths


def _deploy_yaml_candidates(project_root: Path) -> list[Path]:
    candidates = [project_root / "deploy.yaml"]
    codd_dir = find_codd_dir(project_root)
    if codd_dir is not None:
        candidates.append(codd_dir / "deploy.yaml")
    return _dedupe_paths(candidates)


def _deploy_yaml_sections(payload: dict[str, Any]) -> list[str]:
    sections: list[str] = []
    for step in _deploy_yaml_steps(payload):
        name = step.get("name") if isinstance(step, dict) else step
        if isinstance(name, str) and name.strip():
            sections.append(_section_key(name))
    return _dedupe_strings(sections)


def _deploy_yaml_steps(payload: dict[str, Any]) -> list[Any]:
    steps: list[Any] = []
    root_steps = payload.get("steps")
    if isinstance(root_steps, list):
        steps.extend(root_steps)

    targets = payload.get("targets")
    if isinstance(targets, dict):
        for target in targets.values():
            if isinstance(target, dict) and isinstance(target.get("steps"), list):
                steps.extend(target["steps"])
    return steps


def _deploy_yaml_target_ref(payload: dict[str, Any]) -> str | None:
    target_ref = payload.get("target") or payload.get("deploy_target_ref")
    if isinstance(target_ref, str) and target_ref:
        return target_ref
    targets = payload.get("targets")
    if isinstance(targets, dict) and len(targets) == 1:
        return next(iter(targets))
    return None


def _frontmatter_target_ref(frontmatter: dict[str, Any]) -> str | None:
    for source in (frontmatter, codd_block(frontmatter) or {}):
        for key in ("deploy_target_ref", "deploy_target", "target"):
            value = source.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _extract_markdown_sections(body: str) -> list[str]:
    return [_section_key(match.group(1)) for match in MARKDOWN_H2_RE.finditer(body)]


def _frontmatter_value(frontmatter: dict[str, Any], *keys: str) -> Any:
    """Read ``keys`` from frontmatter, falling back to the nested ``codd:`` block.

    CoDD-generated documents nest metadata under ``codd:``; hand-written
    deployment docs use top-level keys. Top-level keys always win.
    """
    nested = codd_block(frontmatter) or {}
    for source in (frontmatter, nested):
        for key in keys:
            value = source.get(key)
            if value:
                return value
    return None


def _runtime_state_for_section(section: str) -> tuple[RuntimeStateKind, str, str] | None:
    normalized = section.lower()
    if "migrate" in normalized or "migration" in normalized:
        return RuntimeStateKind.DB_SCHEMA, "database_schema", "migration step"
    if "seed" in normalized:
        return RuntimeStateKind.DB_SEED, "seed_data", "seed step"
    if "start" in normalized or normalized in {"up", "server"} or "server" in normalized:
        return RuntimeStateKind.SERVER_RUNNING, "server", "start server"
    return None


def _runtime_kind_for_impl(impl_id: str) -> RuntimeStateKind | None:
    path = impl_id.lower()
    name = Path(path).name
    if "prisma/migrations/" in path or "/migrations/" in path or "migration" in name:
        return RuntimeStateKind.DB_SCHEMA
    if "seed" in name or "/seed" in path:
        return RuntimeStateKind.DB_SEED
    if name in {"main.ts", "main.js", "server.ts", "server.js", "app.ts", "app.js", "index.ts", "index.js"}:
        return RuntimeStateKind.SERVER_RUNNING

    for binding in load_deployment_bindings():
        if binding["impl_re"].search(impl_id):
            return binding["runtime_state_kind"]
    return None


def _verification_matches_runtime(
    runtime_state: RuntimeStateNode,
    verification_test: VerificationTestNode,
) -> bool:
    target = verification_test.target.lower()
    state_target = runtime_state.target.lower()
    if state_target and state_target in target:
        return True
    if runtime_state.kind is RuntimeStateKind.DB_SEED:
        return _mentions_any(target, ("login", "user", "seed"))
    if runtime_state.kind is RuntimeStateKind.DB_SCHEMA:
        return _mentions_any(target, ("schema", "migration", "migrate", "database", "db"))
    if runtime_state.kind is RuntimeStateKind.SERVER_RUNNING:
        return _mentions_any(target, ("health", "server", "start", "running", "home"))
    if runtime_state.kind is RuntimeStateKind.FILE_PRESENT:
        return _mentions_any(
            target,
            ("build", "image", "container", "deploy", "compose", "smoke", "artifact"),
        )
    if runtime_state.kind is RuntimeStateKind.ENV_VAR_SET:
        return _mentions_any(target, ("env", "config", "secret"))
    return False


def _matching_impl_files(section: str, impl_ids: list[str]) -> list[str]:
    normalized = section.lower()
    matches: list[str] = []
    for impl_id in impl_ids:
        path = impl_id.lower()
        name = Path(path).name
        if ("migrate" in normalized or "migration" in normalized) and (
            "prisma/migrations/" in path or "/migrations/" in path or "schema.prisma" in path
        ):
            matches.append(impl_id)
        elif "seed" in normalized and ("seed" in name or "/seed" in path):
            matches.append(impl_id)
        elif ("start" in normalized or normalized in {"up", "server"} or "server" in normalized) and name in {
            "main.ts",
            "main.js",
            "server.ts",
            "server.js",
            "app.ts",
            "app.js",
            "index.ts",
            "index.js",
        }:
            matches.append(impl_id)
        elif "build" in normalized and name in {"package.json", "dockerfile"}:
            matches.append(impl_id)
    return matches


def _verification_target(path: Path) -> str:
    content = path.read_text(encoding="utf-8", errors="ignore")
    url_match = URL_PATH_RE.search(content)
    if url_match:
        return url_match.group(0).rstrip(".,)'\"")

    name = path.name
    for marker in (".test.", ".spec."):
        if marker in name:
            return name.split(marker, 1)[0]
    return path.stem


def _verification_template_ref(
    path: Path,
    *,
    cdp_browser_journey: bool = False,
    e2e_modality: str | None = None,
) -> str:
    """Pick the verification RUNNER for a test file.

    #3 — route TypeScript/JavaScript e2e tests by project MODALITY, not by
    extension alone. Previously ANY ``.ts/.tsx/.js/.jsx`` mapped to
    ``playwright`` unconditionally, so a CLI project's vitest e2e ran as
    ``npx playwright test`` → "No tests found" (a harness bug). Now:

    * ``e2e_modality == "browser"`` → ``playwright`` (browser e2e).
    * ``e2e_modality == "cli"``     → ``vitest`` (CLI e2e: ``npx vitest run``).
    * ``e2e_modality`` unknown/None → LEGACY ``playwright`` (backward compatible
      for projects that do not declare a type; ``.sh`` still → ``curl``).

    ``device`` modality has no built-in runner template yet, so it also keeps
    the legacy ``playwright`` default rather than silently dropping the test.

    A ``.py`` e2e file routes to ``pytest_http`` (Python HTTP e2e), the
    language-native runner emitted by the language-aware web harness
    (:mod:`codd.e2e_harness`). The TS/JS modality routing and ``.sh`` → ``curl``
    behavior are unchanged (generality: node-targeting behavior must not move).
    """
    if cdp_browser_journey:
        return "cdp_browser"
    if path.suffix in {".ts", ".tsx", ".js", ".jsx"}:
        modality = (e2e_modality or "").strip().lower()
        if modality == "cli":
            return "vitest"
        return "playwright"
    if path.suffix == ".py":
        return "pytest_http"
    if path.suffix == ".sh":
        return "curl"
    return "document"


def _has_cdp_browser_template(config: dict[str, Any]) -> bool:
    verification = config.get("verification")
    if not isinstance(verification, dict):
        return False
    templates = verification.get("templates")
    return isinstance(templates, dict) and "cdp_browser" in templates


def _iter_design_doc_user_journeys(design_docs: list | dict) -> Iterable[tuple[str, dict[str, Any]]]:
    if isinstance(design_docs, dict):
        iterable = design_docs.items()
    else:
        iterable = enumerate(design_docs)

    for key, metadata in iterable:
        if not isinstance(metadata, dict):
            continue
        source_id = _design_doc_source_id(key, metadata)
        journeys = _design_doc_user_journey_entries(metadata)
        for journey in journeys:
            yield source_id, journey


def _design_doc_source_id(key: Any, metadata: dict[str, Any]) -> str:
    if isinstance(key, str):
        return _normalize_output_path(key)
    for field in ("id", "node_id", "path"):
        value = metadata.get(field)
        if isinstance(value, Path):
            return _normalize_output_path(value.as_posix())
        if isinstance(value, str) and value:
            return _normalize_output_path(value)
    return f"design_doc:{key}"


def _design_doc_user_journey_entries(metadata: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect ``user_journeys`` from all three frontmatter positions.

    Previously only ``attributes["user_journeys"]`` (the extractor's lifted
    top-level copy) and ``frontmatter["user_journeys"]`` were read. A journey
    authored under the canonical ``frontmatter.codd.user_journeys`` block (the
    position the generator emits) is never lifted into ``attributes`` and is not
    a top-level frontmatter key, so it produced NO ``verification:cdp_browser``
    node — a dormant declaration.

    :func:`codd.dag.metadata_access.collect_structured_entries` reads the union
    of ``attrs[key]`` + ``attrs["frontmatter"][key]`` + ``attrs["frontmatter"]
    ["codd"][key]`` with the proven top-level de-dup (the raw top-level
    frontmatter copy is read only when the lifted copy is absent, so a top-level
    journey is not counted twice; the ``frontmatter.codd`` copy is always read).

    Build a view that places the lifted copy at the top level (``user_journeys``)
    and forwards the raw ``frontmatter`` so the shared helper handles both the
    builder-supplied metadata (which has ``attributes``) and the
    :func:`_load_design_doc_records` shape (frontmatter-only).
    """

    view: dict[str, Any] = {}
    attributes = metadata.get("attributes")
    if isinstance(attributes, dict):
        view["user_journeys"] = attributes.get("user_journeys")
    frontmatter = metadata.get("frontmatter")
    if isinstance(frontmatter, dict):
        view["frontmatter"] = frontmatter
    return collect_structured_entries(view, "user_journeys")


def _journey_name(journey: dict[str, Any]) -> str | None:
    value = journey.get("name")
    if not isinstance(value, str):
        return None
    name = value.strip()
    return name or None


def _verification_target_for_journey(journey: dict[str, Any], fallback: str) -> str:
    steps = journey.get("cdp_steps") if isinstance(journey.get("cdp_steps"), list) else journey.get("steps")
    for step in _as_list(steps):
        if not isinstance(step, dict):
            continue
        target = step.get("target") or step.get("url") or step.get("path")
        if isinstance(target, str) and target.strip():
            return target.strip()
    return fallback


def _unique_verification_identifier(
    tests: dict[str, VerificationTestNode],
    base_identifier: str,
    source_id: str,
) -> str:
    if base_identifier not in tests:
        return base_identifier

    source_slug = _slug(source_id)
    candidate = f"{base_identifier}:{source_slug}"
    if candidate not in tests:
        return candidate

    index = 2
    while f"{candidate}:{index}" in tests:
        index += 1
    return f"{candidate}:{index}"


def _load_design_doc_records(project_root: Path, config: dict[str, Any]) -> list[dict[str, Any]]:
    patterns = _design_doc_patterns(config)
    records: list[dict[str, Any]] = []
    for path in _glob_paths(project_root, patterns):
        if not path.is_file():
            continue
        frontmatter, body = _split_frontmatter(path.read_text(encoding="utf-8", errors="ignore"))
        records.append(
            {
                "id": _relative_id(path, project_root),
                "path": path,
                "frontmatter": frontmatter,
                "body": body,
                "acceptance_criteria": _frontmatter_value(frontmatter, "acceptance_criteria"),
            }
        )
    return records


def _design_doc_patterns(config: dict[str, Any]) -> list[str]:
    direct = config.get("design_doc_patterns")
    if direct:
        return [str(item) for item in _as_list(direct)]

    dag = config.get("dag", {})
    if isinstance(dag, dict):
        node_extraction = dag.get("node_extraction", {})
        if isinstance(node_extraction, dict) and node_extraction.get("design_glob"):
            return [str(item) for item in _as_list(node_extraction["design_glob"])]
        if dag.get("design_doc_patterns"):
            return [str(item) for item in _as_list(dag["design_doc_patterns"])]

    scan = config.get("scan", {})
    if isinstance(scan, dict) and scan.get("doc_dirs"):
        patterns: list[str] = []
        for doc_dir in _as_list(scan["doc_dirs"]):
            base = str(doc_dir).strip().strip("/") or "docs"
            patterns.append(f"{base}/design/*.md")
        return patterns
    return ["docs/design/*.md"]


def _iter_design_docs(design_docs: list | dict) -> Iterable[dict[str, str]]:
    if isinstance(design_docs, dict):
        iterable = [{"id": key, **value} if isinstance(value, dict) else {"id": key, "value": value} for key, value in design_docs.items()]
    else:
        iterable = list(design_docs)

    for index, design_doc in enumerate(iterable):
        doc_id = f"design_doc:{index + 1}"
        criteria = ""
        if isinstance(design_doc, dict):
            doc_id = str(design_doc.get("id") or design_doc.get("node_id") or design_doc.get("path") or doc_id)
            frontmatter = design_doc.get("frontmatter")
            if isinstance(frontmatter, dict):
                criteria = _criteria_text(_frontmatter_value(frontmatter, "acceptance_criteria", "criteria"))
            explicit = design_doc.get("acceptance_criteria") or design_doc.get("criteria")
            body = design_doc.get("body")
            if not criteria and not explicit and isinstance(body, str) and body and isinstance(frontmatter, dict):
                body = body_with_operation_flow(body, frontmatter)
            criteria = criteria or _criteria_text(explicit or body or design_doc)
        else:
            attributes = getattr(design_doc, "attributes", {})
            if isinstance(attributes, dict):
                frontmatter = attributes.get("frontmatter", {})
                if isinstance(frontmatter, dict):
                    criteria = _criteria_text(_frontmatter_value(frontmatter, "acceptance_criteria", "criteria"))
            doc_id = str(getattr(design_doc, "id", doc_id))
            criteria = criteria or _criteria_text(design_doc)
        yield {"id": _normalize_output_path(doc_id), "criteria": criteria}


def _criteria_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_criteria_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(f"{key}: {_criteria_text(item)}" for key, item in value.items())
    return str(value)


def _deployment_keywords(text: str) -> set[str]:
    normalized = text.lower()
    keywords: set[str] = set()
    keyword_groups = {
        "migrate": ("migrate", "migration"),
        "seed": ("seed",),
        "build": ("build",),
        "start": ("start", "server", "up"),
    }
    for keyword, needles in keyword_groups.items():
        if any(needle in normalized for needle in needles):
            keywords.add(keyword)
    return keywords


def _mentions_any(text: str, needles: tuple[str, ...]) -> bool:
    normalized = text.lower()
    return any(needle in normalized for needle in needles)


def _iter_impl_files(impl_files: Any) -> Iterable[Any]:
    if isinstance(impl_files, dict):
        return impl_files.keys()
    return impl_files


def _impl_file_id(impl_file: Any) -> str:
    if isinstance(impl_file, str):
        return _normalize_output_path(impl_file)
    if isinstance(impl_file, Path):
        return _normalize_output_path(impl_file.as_posix())
    node_id = getattr(impl_file, "id", None)
    if isinstance(node_id, str):
        return _normalize_output_path(node_id)
    return _normalize_output_path(str(impl_file))


def _glob_paths(project_root: Path, patterns: Iterable[str]) -> list[Path]:
    """Glob ``patterns`` under the root, dropping out-of-root (symlink) matches.

    Routes each pattern through the shared :func:`codd.path_safety.iter_project_glob`
    jail: a matched ``tests/e2e/*.spec.ts`` that is a symlink to a file outside the
    project tree would otherwise resolve to its out-of-root target, get synthesized
    into a ``verification:e2e:/abs/outside`` node, and have the external file read
    (path-escape leak). The shared closure resolves each match (following symlinks)
    and keeps only in-root ones. In-root matches are unchanged.
    """
    paths: dict[str, Path] = {}
    for pattern in patterns:
        for resolved in iter_project_glob(project_root, pattern):
            paths[str(resolved)] = resolved
    return [paths[key] for key in sorted(paths)]


def _existing_files(paths: Iterable[Path]) -> list[Path]:
    return [path for path in _dedupe_paths(paths) if path.is_file()]


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    deduped: dict[str, Path] = {}
    for path in paths:
        resolved = Path(path).resolve()
        deduped[str(resolved)] = resolved
    return [deduped[key] for key in sorted(deduped)]


def _dedupe_strings(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _dedupe_edges(
    edges: Iterable[tuple[str, str, str, dict[str, Any]]],
) -> list[tuple[str, str, str, dict[str, Any]]]:
    result: list[tuple[str, str, str, dict[str, Any]]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for from_id, to_id, kind, attributes in edges:
        key = (from_id, to_id, kind, repr(sorted(attributes.items())))
        if key in seen:
            continue
        seen.add(key)
        result.append((from_id, to_id, kind, attributes))
    return result


def _read_yaml_mapping(path: Path) -> dict[str, Any]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return payload if isinstance(payload, dict) else {}


def _load_project_config_or_empty(project_root: Path) -> dict[str, Any]:
    try:
        return load_project_config(project_root)
    except (FileNotFoundError, ValueError):
        return {}


def _jailed_project_path(project_root: Path, path_text: str) -> Path | None:
    """Resolve a config document path, returning ``None`` when it escapes the root.

    A configured ``deployment.documents[*].path`` may be absolute; one pointing
    outside the project root must not be read (path-escape leak). In-root paths
    keep their existing behaviour. Delegates to the shared
    :func:`codd.path_safety.resolve_project_path` jail so the same raw document
    path is rejected/accepted identically across every reader.
    """
    return resolve_project_path(project_root, path_text)


def _relative_id(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return path.as_posix()


def _normalize_output_path(path_text: str) -> str:
    return Path(path_text).as_posix().lstrip("./")


def _section_key(value: str) -> str:
    return _slug(value.strip().split("{", 1)[0])


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", value.strip().lower()).strip("_")
    return slug or "unknown"


def _as_str_list(value: Any) -> list[str]:
    return [str(item) for item in _as_list(value) if str(item).strip()]
