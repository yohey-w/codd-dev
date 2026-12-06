"""Build a project-wide DAG for completeness checks."""

from __future__ import annotations

import json
import logging
import fnmatch
import os
import re
import warnings
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from codd.config import load_project_config
from codd.discovery import scan_exclude_patterns as shared_scan_exclude_patterns
from codd.operation_flow import body_with_operation_flow
from codd.parsing._shared import (
    CPP_INCLUDE_RE as _SHARED_CPP_INCLUDE_RE,
    CSHARP_NAMESPACE_RE as _SHARED_CSHARP_NAMESPACE_RE,
    CSHARP_USING_RE as _SHARED_CSHARP_USING_RE,
    ESM_EXTENSION_SWAP,
    JAVA_IMPORT_RE as _SHARED_JAVA_IMPORT_RE,
    JAVA_PACKAGE_RE as _SHARED_JAVA_PACKAGE_RE,
    cpp_include_candidate_paths,
    strip_bom,
)
from codd.path_safety import iter_project_glob, resolve_project_path
from codd.dag import DAG, Edge, Node
from codd.dag.coverage_axes import CoverageAxis, extract_coverage_axes_from_design_doc, extract_coverage_axes_from_lexicon
from codd.dag.extractor import extract_design_doc_metadata, extract_imports, scan_capability_evidence
from codd.dag.metadata_access import collect_structured_entries
from codd.llm.design_doc_extractor import (
    ExpectedExtraction,
    extract_expected_artifacts_for_file,
    load_cached_expected_extraction,
)
from codd.deployment.extractor import (
    deployment_doc_attributes,
    extract_deployment_docs,
    extract_runtime_states,
    extract_verification_tests,
    infer_deployment_edges,
    runtime_state_attributes,
    verification_test_attributes,
)


LOGGER = logging.getLogger(__name__)
DEFAULTS_DIR = Path(__file__).parent / "defaults"
DEFAULT_PROJECT_TYPE = "generic"
_DAG_BUILD_CACHE: dict[str, Any] = {}
LEGACY_IMPLEMENTATION_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".java")
LEGACY_TEST_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".bats")
PLAN_HEADER_RE = re.compile(r"^#{2,6}\s+([A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*)(?:\s+(.+))?$", re.MULTILINE)
OUTPUTS_RE = re.compile(r"(?im)^outputs?[ \t]*:[ \t]*(.*)$")
LEXICON_OUTPUT_PREFIX = "lexicon:"
EXPECTED_ARTIFACT_ATTRIBUTE_KEYS = (
    "id",
    "title",
    "scope",
    "source",
    "path",
    "file",
    "output",
    "artifact_path",
    "value",
    "depends_on",
    "derived_from",
    "description",
    "acceptance_criteria",
    "tags",
    "priority",
    "owner",
    "journey",
    "browser_requirements",
    "runtime_requirements",
)


def build_dag(project_root: Path, settings: dict[str, Any] | None = None) -> DAG:
    """Scan ``project_root`` and write ``.codd/dag.json``."""

    root = Path(project_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"project root not found: {root}")

    dag_settings = load_dag_settings(root, settings)

    dag = DAG()
    design_docs = _add_design_docs(dag, root, dag_settings)
    impl_nodes = _add_impl_files(dag, root, dag_settings)
    test_nodes = _add_test_files(dag, root, dag_settings)

    _add_design_edges(dag, root, design_docs, impl_nodes)
    _add_design_doc_expected_extractions(dag, root, dag_settings, design_docs)
    _add_import_edges(dag, root, impl_nodes, test_nodes, dag_settings)
    _add_tested_by_edges(dag, root, impl_nodes, test_nodes, dag_settings)
    _add_expected_nodes(dag, root, dag_settings, impl_nodes)
    _add_design_doc_expected_outcome_edges(dag, design_docs)
    _add_plan_tasks(dag, root, dag_settings)
    _add_deployment_graph(dag, root, design_docs, impl_nodes)
    _attach_coverage_axes(dag, root, dag_settings)

    _warn_source_completeness(root, dag_settings, impl_nodes, test_nodes)

    write_dag_json(dag, root, default_dag_json_path(root))
    return dag


def reset_dag_cache(project_root: Path | None = None) -> None:
    """Clear in-process DAG builder cache state.

    The builder currently rebuilds eagerly, but repair verification calls this
    public hook per attempt so future memoization cannot leak stale DAG state.
    """

    if project_root is None:
        _DAG_BUILD_CACHE.clear()
        return
    _DAG_BUILD_CACHE.pop(str(Path(project_root).resolve()), None)


def load_dag_settings(project_root: Path, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load project-type defaults and apply ``codd.yaml dag:`` overrides."""

    root = Path(project_root).resolve()
    project_config = _load_project_config_or_empty(root)

    requested_settings = settings or {}
    project_type = _project_type(requested_settings) or _project_type(project_config) or _detect_project_type(root)
    merged = _read_default_settings(project_type)
    merged = _deep_merge(merged, _dag_overrides(project_config))
    merged = _deep_merge(merged, _dag_overrides(requested_settings))
    merged["project_type"] = project_type
    implementation_suffixes, test_suffixes = _load_suffix_config(root, merged)
    merged["implementation_suffixes"] = implementation_suffixes
    merged["test_suffixes"] = test_suffixes
    _apply_scan_patterns(merged, project_config)
    _apply_scan_patterns(merged, requested_settings)
    _apply_common_node_patterns(merged, project_config)
    _apply_common_node_patterns(merged, requested_settings)
    merged["coherence"] = _coherence_settings(project_config, requested_settings)
    merged["extraction"] = _extraction_settings(project_config, requested_settings)
    merged.setdefault("design_doc_patterns", [])
    merged.setdefault("impl_file_patterns", [])
    merged.setdefault("test_file_patterns", [])
    merged.setdefault("common_node_patterns", [])
    # cmd_444 v2.11.0: implementation_plan.md is no longer the entry point.
    # `codd implement` now takes design_node + output_paths directly. Any
    # `plan_task_file` value present in legacy codd.yaml is silently ignored.
    merged.setdefault("lexicon_file", "project_lexicon.yaml")
    return merged


def _load_project_config_or_empty(project_root: Path) -> dict[str, Any]:
    try:
        return load_project_config(project_root)
    except (FileNotFoundError, ValueError):
        return {}


def default_dag_json_path(project_root: Path) -> Path:
    return Path(project_root) / ".codd" / "dag.json"


def default_dag_mermaid_path(project_root: Path) -> Path:
    return Path(project_root) / ".codd" / "dag.mmd"


def dag_to_dict(dag: DAG, project_root: Path) -> dict[str, Any]:
    """Serialize a DAG using the stable `.codd/dag.json` schema."""

    payload = {
        "version": "1",
        "built_at": datetime.now(timezone.utc).isoformat(),
        # RELATIVE on purpose: an absolute path bakes the builder's machine into a
        # committed artifact (`.codd/dag.json`), so the same tree serialized on two
        # machines produced two different files and a worktree path that exists for
        # nobody else shipped in a public repo.
        "project_root": ".",
        "nodes": [
            {
                "id": node.id,
                "kind": node.kind,
                "path": node.path,
                "attributes": _dag_json_attributes(node.attributes),
            }
            for node in sorted(dag.nodes.values(), key=lambda item: item.id)
        ],
        "edges": [_edge_to_dict(edge) for edge in sorted(dag.edges, key=lambda item: (item.from_id, item.to_id, item.kind))],
        "cycles": dag.detect_cycles(),
    }
    coverage_axes = getattr(dag, "coverage_axes", [])
    if coverage_axes:
        payload["coverage_axes"] = [
            axis.to_dict() if isinstance(axis, CoverageAxis) else axis for axis in coverage_axes
        ]
    return payload


def _edge_to_dict(edge: Edge) -> dict[str, Any]:
    payload = {
        "from_id": edge.from_id,
        "to_id": edge.to_id,
        "kind": edge.kind,
    }
    if edge.attributes:
        payload["attributes"] = edge.attributes
    return payload


def _dag_json_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in attributes.items() if key != "expected_extraction"}


def write_dag_json(dag: DAG, project_root: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(dag_to_dict(dag, project_root), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_dag_mermaid(dag: DAG, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_mermaid(dag), encoding="utf-8")


def render_mermaid(dag: DAG) -> str:
    lines = ["flowchart TD"]
    for node in sorted(dag.nodes.values(), key=lambda item: item.id):
        lines.append(f'  {_mermaid_id(node.id)}["{_escape_mermaid(node.kind)}: {_escape_mermaid(node.id)}"]')
    for edge in sorted(dag.edges, key=lambda item: (item.from_id, item.to_id, item.kind)):
        lines.append(
            f"  {_mermaid_id(edge.from_id)} -->|{_escape_mermaid(edge.kind)}| {_mermaid_id(edge.to_id)}"
        )
    return "\n".join(lines) + "\n"


def _add_design_docs(dag: DAG, project_root: Path, settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    design_docs: dict[str, dict[str, Any]] = {}
    aliases: dict[str, str] = {}
    frontmatter_alias = _frontmatter_alias_settings(settings)
    for md_path in _glob_project_paths(
        project_root,
        settings.get("design_doc_patterns", []),
        exclude_patterns=settings.get("scan_exclude_patterns"),
    ):
        if not md_path.is_file():
            continue
        node_id = _relative_id(md_path, project_root)
        metadata = extract_design_doc_metadata(md_path, frontmatter_alias=frontmatter_alias)
        attributes = metadata.get("attributes") or {}
        _validate_design_doc_journey_attributes(node_id, attributes)
        node_kind = (
            "common"
            if _design_doc_declares_common(metadata.get("frontmatter"), attributes)
            else "design_doc"
        )
        _add_node_once(
            dag,
            Node(
                id=node_id,
                kind=node_kind,
                path=node_id,
                attributes={
                    "frontmatter": metadata["frontmatter"],
                    "depends_on": metadata["depends_on"],
                    "node_id": metadata.get("node_id"),
                    **attributes,
                },
            ),
        )
        design_docs[node_id] = {**metadata, "attributes": attributes, "path": md_path}
        if metadata.get("node_id"):
            aliases[str(metadata["node_id"])] = node_id

    for metadata in design_docs.values():
        metadata["aliases"] = aliases
    return design_docs


def _add_impl_files(dag: DAG, project_root: Path, settings: dict[str, Any]) -> dict[str, Path]:
    impl_nodes: dict[str, Path] = {}
    capability_patterns = _capability_patterns(settings)
    implementation_suffixes = _suffix_tuple(settings.get("implementation_suffixes")) or LEGACY_IMPLEMENTATION_SUFFIXES
    common_patterns = _common_node_patterns(settings)
    project_root_resolved = Path(project_root).resolve()
    for file_path in _glob_project_paths(
        project_root,
        settings.get("impl_file_patterns", []),
        exclude_patterns=settings.get("scan_exclude_patterns"),
    ):
        if (
            not file_path.is_file()
            or file_path.suffix not in implementation_suffixes
            or _is_test_file(file_path, project_root)
        ):
            continue
        node_id = _relative_id(file_path, project_root)
        impl_nodes[node_id] = file_path.resolve()
        kind = "impl_file"
        if common_patterns and _path_matches_any_pattern(
            file_path, project_root_resolved, common_patterns
        ):
            kind = "common"
        _add_node_once(
            dag,
            Node(
                id=node_id,
                kind=kind,
                path=node_id,
                attributes={
                    "language": _language_for_path(file_path),
                    "imports": _extract_impl_imports(file_path),
                    "runtime_evidence": _runtime_evidence_for_file(file_path, node_id, capability_patterns),
                },
            ),
        )
    return impl_nodes


def _add_test_files(dag: DAG, project_root: Path, settings: dict[str, Any]) -> dict[str, Path]:
    test_nodes: dict[str, Path] = {}
    test_suffixes = _suffix_tuple(settings.get("test_suffixes")) or LEGACY_TEST_SUFFIXES
    common_patterns = _common_node_patterns(settings)
    project_root_resolved = Path(project_root).resolve()
    for file_path in _glob_project_paths(
        project_root,
        settings.get("test_file_patterns", []),
        exclude_patterns=settings.get("scan_exclude_patterns"),
    ):
        if not file_path.is_file() or file_path.suffix not in test_suffixes or not _is_test_file(file_path, project_root):
            continue
        node_id = _relative_id(file_path, project_root)
        test_nodes[node_id] = file_path.resolve()
        kind = "test_file"
        if common_patterns and _path_matches_any_pattern(
            file_path, project_root_resolved, common_patterns
        ):
            kind = "common"
        _add_node_once(
            dag,
            Node(
                id=node_id,
                kind=kind,
                path=node_id,
                attributes={
                    "language": _language_for_path(file_path),
                    "imports": _extract_test_imports(file_path),
                },
            ),
        )
    return test_nodes


def _add_design_edges(
    dag: DAG,
    project_root: Path,
    design_docs: dict[str, dict[str, Any]],
    impl_nodes: dict[str, Path],
) -> None:
    design_ids = set(design_docs)
    aliases = next(iter(design_docs.values()), {}).get("aliases", {}) if design_docs else {}

    for node_id, metadata in design_docs.items():
        for dependency in metadata.get("depends_on", []):
            target_id = _resolve_design_dependency(dependency, metadata["path"], project_root, design_ids, aliases)
            if target_id:
                dag.add_edge(Edge(from_id=node_id, to_id=target_id, kind="depends_on"))

        body = body_with_operation_flow(str(metadata.get("body", "")), metadata.get("frontmatter") or {})
        for impl_id in impl_nodes:
            if impl_id in body:
                dag.add_edge(Edge(from_id=node_id, to_id=impl_id, kind="expects"))


@dataclass
class ImportResidueReport:
    """Unresolved internal-import residue, computed once and shared (drift-proof).

    GENERIC FIX 1 — the convergence safety-net. Attached to the DAG by
    :func:`_add_import_edges` (the single place import resolution happens) and
    consumed by BOTH the advisory :func:`_warn_unresolved_residue` and the
    first-class ``unresolved_import_residue`` DAG check, so the warning and the
    check can never drift (``codd dag verify`` rebuilds the DAG in-memory, so the
    check reads this exact object). Mirrors the established ``dag.coverage_axes``
    attach. Fields:

    * ``residue`` — ``"<node_id>: <specifier>"`` for each INTERNAL-looking import
      specifier (relative / first-party alias / C++ quote include) that resolved
      to no in-tree node — a discovery gap made visible. This is the SAME list the
      advisory warns about (insertion order preserved).
    * ``internal_import_count`` — total internal-looking specifiers examined
      (resolved + unresolved); it is the SKIP/PASS denominator for the check
      (``0`` means nothing was examined → SKIP, never a vacuous green PASS).

    This is a measurement only; it makes no pass/fail decision (the consumers do).
    """

    residue: list[str]
    internal_import_count: int


def _add_import_edges(
    dag: DAG,
    project_root: Path,
    impl_nodes: dict[str, Path],
    test_nodes: dict[str, Path],
    settings: dict[str, Any],
) -> None:
    aliases = _load_import_aliases(project_root, settings)
    source_nodes = {**impl_nodes, **test_nodes}
    path_to_node = {path: node_id for node_id, path in source_nodes.items()}

    residue: list[str] = []
    internal_import_count = 0
    for node_id, file_path in source_nodes.items():
        imports = dag.nodes[node_id].attributes.get("imports", [])
        seen_targets: set[str] = set()
        for import_ref in imports:
            resolved_any = False
            for target_id in _resolve_import_targets(
                import_ref, file_path, project_root, path_to_node, aliases
            ):
                if not target_id or target_id == node_id:
                    continue
                resolved_any = True
                if target_id in seen_targets:
                    continue
                seen_targets.add(target_id)
                # ``tested_by`` is the canonical relationship between an
                # implementation artifact and a test.  A test importing its
                # implementation is therefore resolved (and is not residue),
                # but adding the inverse ``test -> impl imports`` edge would
                # create a two-node cycle with ``impl -> test tested_by``.
                if node_id in test_nodes and target_id in impl_nodes:
                    continue
                dag.add_edge(Edge(from_id=node_id, to_id=target_id, kind="imports"))
            # GENERIC FIX 1: an INTERNAL-looking specifier (a relative import, or a
            # first-party alias-prefixed one) that resolved to NOTHING is explicit
            # "unresolved residue" — a discovery gap made VISIBLE (surfacing only).
            # We evaluate the (pure, data-driven) internal-looking predicate for
            # EVERY specifier — not only unresolved ones — so we can BOTH collect
            # the residue AND count how many internal-looking specifiers were
            # examined (the SKIP/PASS denominator for the ``unresolved_import_residue``
            # check). No per-language branch: the predicate is shape-driven. The
            # residue membership condition is unchanged, so the advisory warning is
            # byte-for-byte identical.
            if _is_internal_looking_specifier(import_ref, aliases):
                internal_import_count += 1
                if not resolved_any:
                    residue.append(f"{node_id}: {import_ref}")

    # Single source of truth: attach the SAME residue the advisory warns about so
    # the first-class ``unresolved_import_residue`` DAG check consumes one shared
    # measurement and can never drift from the warning.
    dag.import_residue_report = ImportResidueReport(
        residue=residue,
        internal_import_count=internal_import_count,
    )
    _warn_unresolved_residue(residue)


#: JS/TS relative specifier shapes — unambiguously first-party (you cannot write a
#: relative import to an external package), so an unresolved one is a real gap.
def _is_internal_looking_specifier(import_ref: str, aliases: dict[str, list[str]]) -> bool:
    """True for a specifier that can ONLY refer to in-tree code (GENERIC FIX 1).

    Conservative on purpose: only RELATIVE imports (Python ``.b`` / ``..pkg``; JS
    ``./x`` / ``../x``), C++ quote-form local includes, and configured first-party
    ALIAS prefixes count. Absolute dotted/FQN specifiers (``os`` / ``org.junit.*``
    / ``java.util.List``) are NOT flagged — they are usually stdlib/third-party, so
    flagging them would drown the signal in false residue.
    """
    spec = import_ref.strip()
    if not spec:
        return False
    if spec.startswith(_CPP_QUOTE_SPECIFIER):
        return True
    if spec.startswith(_CPP_ANGLE_SPECIFIER):
        return False  # system/STL — external by construction
    if spec in (".", ".."):
        return True
    if spec.startswith("./") or spec.startswith("../"):
        return True
    if spec.startswith("."):  # Python relative (``.b`` / ``..pkg.x``)
        return True
    # Configured first-party alias prefix (e.g. ``@app/…`` → src). The alias map is
    # the project's own DATA declaration that these are first-party.
    for alias_prefix in aliases:
        if alias_prefix and (spec == alias_prefix or spec.startswith(alias_prefix + "/")):
            return True
    return False


def _warn_unresolved_residue(residue: list[str]) -> None:
    """WARN (advisory) when internal-looking specifiers did not resolve."""
    if not residue:
        return
    examples = ", ".join(sorted(residue)[:5])
    warnings.warn(
        f"discovery: {len(residue)} internal-looking import specifier(s) did not "
        f"resolve to any in-tree node (unresolved residue) — e.g. {examples}. "
        f"These are likely missing source files or an under-scoped source set.",
        UserWarning,
        stacklevel=2,
    )


@dataclass
class SourceCompletenessReport:
    """The source-completeness gap, computed once and shared (drift-proof).

    GENERIC FIX 1 — the convergence safety-net. Fields:

    * ``on_disk`` — files on disk whose suffix is a configured source suffix;
    * ``node_count`` — DAG source nodes the on-disk set is compared against;
    * ``missing`` — up to 10 relative ids of on-disk source files NOT covered by
      a source node (the visible gap sample, capped to keep messages bounded);
    * ``source_suffixes`` — the resolved source-suffix set used (DATA, never a
      language/framework literal).

    This is a measurement only: it makes no pass/fail decision. The builder's
    advisory :func:`_warn_source_completeness` and the first-class
    ``source_completeness`` DAG check both consume it, so the warning and the
    check cannot drift.
    """

    on_disk: int
    node_count: int
    missing: list[str]
    source_suffixes: tuple[str, ...]


def source_suffixes_from_settings(settings: dict[str, Any]) -> set[str]:
    """Resolve the DATA-driven set of "source" suffixes (implementation ∪ test).

    Single source of truth shared by :func:`compute_source_completeness` and the
    ``source_completeness`` DAG check, so "what counts as a source file" cannot
    drift between the on-disk scan and the node-set derivation. Carries no
    ``language ==`` / framework literal — the suffixes come entirely from settings
    (falling back to the legacy defaults), so supporting another language is a
    config/suffix change, not a core edit.
    """
    impl_suffixes = set(_suffix_tuple(settings.get("implementation_suffixes")) or LEGACY_IMPLEMENTATION_SUFFIXES)
    test_suffixes = set(_suffix_tuple(settings.get("test_suffixes")) or LEGACY_TEST_SUFFIXES)
    return impl_suffixes | test_suffixes


def compute_source_completeness(
    project_root: Path,
    settings: dict[str, Any],
    source_node_paths: set[Path],
) -> SourceCompletenessReport:
    """Compute the source-completeness gap as a pure, single-source function.

    GENERIC FIX 1 (the convergence safety-net), extracted so the builder's
    advisory ``_warn_source_completeness`` and the first-class
    ``source_completeness`` DAG check share ONE implementation. Counts on-disk
    files whose suffix is a configured source suffix and compares them against
    ``source_node_paths`` (the resolved file paths of the DAG's source nodes).
    ``missing`` is capped at 10 relative ids — the visible gap sample. Surfacing
    only: this function makes no pass/fail decision (the caller decides).
    """
    project_root_resolved = Path(project_root).resolve()
    node_paths = {Path(path).resolve() for path in source_node_paths}
    source_suffixes = source_suffixes_from_settings(settings)
    if not source_suffixes:
        return SourceCompletenessReport(
            on_disk=0,
            node_count=len(node_paths),
            missing=[],
            source_suffixes=(),
        )

    exclude_patterns = settings.get("scan_exclude_patterns")
    missing: list[str] = []
    on_disk = 0
    for file_path in _iter_on_disk_source_files(project_root_resolved, source_suffixes, exclude_patterns):
        on_disk += 1
        if file_path.resolve() not in node_paths:
            if len(missing) < 10:
                missing.append(_relative_id(file_path, project_root_resolved))

    return SourceCompletenessReport(
        on_disk=on_disk,
        node_count=len(node_paths),
        missing=missing,
        source_suffixes=tuple(sorted(source_suffixes)),
    )


def _warn_source_completeness(
    project_root: Path,
    settings: dict[str, Any],
    impl_nodes: dict[str, Path],
    test_nodes: dict[str, Path],
) -> None:
    """WARN (advisory) when on-disk source files outnumber source nodes.

    GENERIC FIX 1 — the convergence safety-net. The DAG's source-bearing nodes are
    materialized from the configured ``source_dirs``/glob patterns; if MORE files
    of the SAME implementation/test suffixes exist on disk (outside that scope)
    they are silently inert — a discovery gap and a false-green risk. We surface
    the gap (count + a few example missing files) so it becomes visible and the
    operator can widen the scope. Surfacing only: never a fail-gate (that would be
    new gating = owner-gated).

    Delegates the gap computation to the shared, pure
    :func:`compute_source_completeness` (the single source of truth also used by
    the first-class ``source_completeness`` DAG check) so the warning text and the
    check can never drift apart. The emitted warning is byte-for-byte unchanged.
    """
    node_paths = {path.resolve() for path in (*impl_nodes.values(), *test_nodes.values())}
    report = compute_source_completeness(project_root, settings, node_paths)

    if report.on_disk > report.node_count and report.missing:
        examples = ", ".join(report.missing[:5])
        warnings.warn(
            f"discovery: {report.on_disk} source file(s) on disk but only {report.node_count} "
            f"source node(s) in the DAG — {len(report.missing)} file(s) are outside the "
            f"configured source scope and will be inert (e.g. {examples}). Consider "
            f"widening source_dirs / impl_file_patterns.",
            UserWarning,
            stacklevel=2,
        )


def _iter_on_disk_source_files(
    project_root: Path,
    source_suffixes: set[str],
    exclude_patterns: Any,
):
    """Yield on-disk files whose suffix is a source suffix (ignored dirs pruned)."""
    from codd.discovery import DEFAULT_IGNORED_DIRS

    excludes = [
        str(pattern)
        for pattern in _as_list(exclude_patterns)
        if isinstance(pattern, str) and pattern.strip()
    ]
    for root, dirs, files in os.walk(project_root):
        dirs[:] = [
            d for d in dirs
            if d not in DEFAULT_IGNORED_DIRS and d != "codd" and not d.startswith(".")
        ]
        for fname in files:
            if Path(fname).suffix not in source_suffixes:
                continue
            file_path = Path(root) / fname
            if excludes and _path_matches_any_pattern(file_path, project_root, excludes):
                continue
            yield file_path


def _add_tested_by_edges(
    dag: DAG,
    project_root: Path,
    impl_nodes: dict[str, Path],
    test_nodes: dict[str, Path],
    settings: dict[str, Any],
) -> None:
    path_to_node = {path: node_id for node_id, path in impl_nodes.items()}
    aliases = _load_import_aliases(project_root, settings)
    existing_edges = {(edge.from_id, edge.to_id, edge.kind) for edge in dag.edges}

    for test_id, test_path in test_nodes.items():
        for target_id in _infer_test_targets(test_path, project_root, path_to_node, aliases):
            edge_key = (target_id, test_id, "tested_by")
            if edge_key not in existing_edges:
                dag.add_edge(Edge(from_id=target_id, to_id=test_id, kind="tested_by"))
                existing_edges.add(edge_key)


def _add_plan_tasks(dag: DAG, project_root: Path, settings: dict[str, Any]) -> None:
    plan_path = _jailed_project_path(project_root, str(settings.get("plan_task_file", "")))
    if plan_path is None or not plan_path.is_file():
        return

    content = plan_path.read_text(encoding="utf-8", errors="ignore")
    matches = list(PLAN_HEADER_RE.finditer(content))
    plan_rel = _relative_id(plan_path, project_root)

    for index, match in enumerate(matches):
        task_id = match.group(1)
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        section = content[start:end]
        outputs = _extract_outputs(section)
        if not outputs:
            continue

        node_id = f"{plan_path.name}#{task_id}"
        _add_node_once(
            dag,
            Node(
                id=node_id,
                kind="plan_task",
                path=plan_rel,
                attributes={
                    "task_id": task_id,
                    "description": (match.group(2) or "").strip(),
                    "expected_outputs": outputs,
                },
            ),
        )
        for output in outputs:
            edge = _plan_task_output_edge(dag, node_id, output)
            if edge is not None:
                dag.add_edge(edge)


def _add_expected_nodes(
    dag: DAG,
    project_root: Path,
    settings: dict[str, Any],
    impl_nodes: dict[str, Path],
) -> None:
    lexicon_path = _jailed_project_path(project_root, str(settings.get("lexicon_file", "project_lexicon.yaml")))
    if lexicon_path is None or not lexicon_path.is_file():
        return

    payload = yaml.safe_load(lexicon_path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        return
    artifacts = payload.get("required_artifacts", [])
    if not isinstance(artifacts, list):
        return

    for index, artifact in enumerate(artifacts):
        if not isinstance(artifact, dict):
            continue
        artifact_id = str(artifact.get("id") or f"artifact-{index + 1}")
        node_id = artifact_id if artifact_id.startswith("lexicon:") else f"lexicon:{artifact_id}"
        _add_node_once(
            dag,
            Node(id=node_id, kind="expected", path=None, attributes=_expected_artifact_attributes(artifact)),
        )
        for target in _artifact_target_paths(artifact):
            target_id = _normalize_output_path(target)
            if target_id in impl_nodes:
                dag.add_edge(Edge(from_id=node_id, to_id=target_id, kind="represents"))


def _add_design_doc_expected_outcome_edges(dag: DAG, design_docs: dict[str, dict[str, Any]]) -> None:
    existing_edges = {
        (edge.from_id, edge.to_id, edge.kind, _edge_attributes_key(edge.attributes))
        for edge in dag.edges
    }

    for node_id in design_docs:
        attributes = dag.nodes[node_id].attributes
        journey_names = _design_doc_journey_names(attributes)
        for journey in _design_doc_journey_entries(attributes):
            journey_name = journey.get("name") if isinstance(journey.get("name"), str) else None
            for ref in _as_list(journey.get("expected_outcome_refs")):
                if not isinstance(ref, str) or not ref.strip():
                    continue
                ref = ref.strip()
                if ref.startswith("lexicon:"):
                    if ref not in dag.nodes or dag.nodes[ref].kind != "expected":
                        warnings.warn(
                            f"{node_id} user_journeys expected_outcome_refs points to missing lexicon node: {ref}",
                            UserWarning,
                            stacklevel=2,
                        )
                        continue
                    edge_attributes = {"source": "expected_outcome_refs", "ref": ref}
                    if journey_name:
                        edge_attributes["journey"] = journey_name
                    edge_key = (node_id, ref, "expects", _edge_attributes_key(edge_attributes))
                    if edge_key not in existing_edges:
                        dag.add_edge(Edge(from_id=node_id, to_id=ref, kind="expects", attributes=edge_attributes))
                        existing_edges.add(edge_key)
                    continue

                if ref.startswith("design:"):
                    # Same-document journey refs are represented inside the
                    # design_doc attributes, so node-level self edges are skipped.
                    _ = ref.removeprefix("design:") in journey_names
                    continue

                warnings.warn(
                    f"{node_id} user_journeys expected_outcome_refs has unknown prefix: {ref}",
                    UserWarning,
                    stacklevel=2,
                )


def _add_design_doc_expected_extractions(
    dag: DAG,
    project_root: Path,
    settings: dict[str, Any],
    design_docs: dict[str, dict[str, Any]],
) -> None:
    if not design_docs:
        return

    project_config = _load_project_config_or_empty(project_root)
    extraction_settings = _design_doc_extraction_settings(settings, project_config)
    enabled = bool(extraction_settings.get("enabled") or extraction_settings.get("auto_extract"))
    force = bool(extraction_settings.get("force"))

    for node_id, metadata in design_docs.items():
        doc_path = metadata.get("path")
        if not isinstance(doc_path, Path):
            continue
        extraction = None
        if not force:
            extraction = load_cached_expected_extraction(project_root, doc_path)
        if extraction is None and enabled:
            try:
                extraction = extract_expected_artifacts_for_file(
                    doc_path,
                    project_root,
                    config=project_config,
                    force=force,
                )
            except Exception as exc:
                warnings.warn(
                    f"{node_id} expected extraction failed: {exc}",
                    UserWarning,
                    stacklevel=2,
                )
                continue
        if extraction is None:
            continue
        dag.nodes[node_id].attributes["expected_extraction"] = extraction.to_dict()
        _add_expected_extraction_edges(dag, node_id, extraction)


def _design_doc_extraction_settings(settings: dict[str, Any], project_config: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in (
        project_config.get("design_doc_extraction"),
        (project_config.get("llm") or {}).get("design_doc_extraction") if isinstance(project_config.get("llm"), dict) else None,
        settings.get("design_doc_extraction"),
    ):
        if isinstance(source, dict):
            merged = _deep_merge(merged, source)
    return merged


def _add_expected_extraction_edges(dag: DAG, design_doc_id: str, extraction: ExpectedExtraction) -> None:
    existing_edges = {
        (edge.from_id, edge.to_id, edge.kind, _edge_attributes_key(edge.attributes))
        for edge in dag.edges
    }

    for expected_node in extraction.expected_nodes:
        target_id = _resolve_expected_hint(dag, expected_node.path_hint)
        if not target_id:
            continue
        attributes = {
            "source": "expected_extraction",
            "path_hint": expected_node.path_hint,
        }
        edge_key = (design_doc_id, target_id, "expects", _edge_attributes_key(attributes))
        if edge_key not in existing_edges:
            dag.add_edge(Edge(from_id=design_doc_id, to_id=target_id, kind="expects", attributes=attributes))
            existing_edges.add(edge_key)

    for expected_edge in extraction.expected_edges:
        from_id = _resolve_expected_hint(dag, expected_edge.from_path_hint)
        to_id = _resolve_expected_hint(dag, expected_edge.to_path_hint)
        if not from_id or not to_id:
            continue
        attributes = {
            "source": "expected_extraction",
            "rationale": expected_edge.rationale,
            **expected_edge.attributes,
        }
        edge_key = (from_id, to_id, expected_edge.kind, _edge_attributes_key(attributes))
        if edge_key not in existing_edges:
            dag.add_edge(Edge(from_id=from_id, to_id=to_id, kind=expected_edge.kind, attributes=attributes))
            existing_edges.add(edge_key)


def _resolve_expected_hint(dag: DAG, path_hint: str) -> str | None:
    hint = _normalize_expected_hint(path_hint)
    if not hint:
        return None
    nodes = sorted(dag.nodes.values(), key=lambda item: item.id)
    for node in nodes:
        for candidate in _expected_node_candidates(node):
            if hint == candidate or hint == Path(candidate).name:
                return node.id
    for node in nodes:
        for candidate in _expected_node_candidates(node):
            if fnmatch.fnmatchcase(candidate, hint):
                return node.id
    for node in nodes:
        for candidate in _expected_node_candidates(node):
            if hint.lower() in candidate.lower() or Path(hint).stem.lower() == Path(candidate).stem.lower():
                return node.id
    return None


def _expected_node_candidates(node: Node) -> list[str]:
    return [_normalize_expected_hint(value) for value in (node.id, node.path) if value]


def _normalize_expected_hint(value: str) -> str:
    normalized = str(value or "").strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _add_deployment_graph(
    dag: DAG,
    project_root: Path,
    design_docs: dict[str, dict[str, Any]],
    impl_nodes: dict[str, Path],
) -> None:
    project_config = _load_project_config_or_empty(project_root)
    deployment_docs = extract_deployment_docs(project_root, project_config)
    runtime_states = extract_runtime_states(
        project_root,
        deployment_docs,
        [{"id": node_id, **metadata} for node_id, metadata in design_docs.items()],
        project_config,
    )
    verification_tests = extract_verification_tests(project_root, project_config, design_docs)

    from codd.deployment.extractor import (
        auto_runtime_states_for_impl,
        discover_deployment_impl_candidates,
    )

    capability_patterns = _capability_patterns(project_config)
    auto_impl_paths: list[Path] = []
    for impl_path in discover_deployment_impl_candidates(project_root, deployment_docs):
        rel_id = impl_path.relative_to(project_root).as_posix()
        if rel_id in dag.nodes:
            continue
        _add_node_once(
            dag,
            Node(
                id=rel_id,
                kind="impl_file",
                path=rel_id,
                attributes={
                    "language": _language_for_path(impl_path),
                    "imports": [],
                    "runtime_evidence": _runtime_evidence_for_file(impl_path, rel_id, capability_patterns),
                    "auto_registered_for_deployment": True,
                },
            ),
        )
        impl_nodes[rel_id] = impl_path.resolve()
        auto_impl_paths.append(impl_path)

    if auto_impl_paths:
        existing_state_ids = {state.identifier for state in runtime_states}
        for runtime_state in auto_runtime_states_for_impl(auto_impl_paths, project_root):
            if runtime_state.identifier in existing_state_ids:
                continue
            runtime_states.append(runtime_state)
            existing_state_ids.add(runtime_state.identifier)

    for deployment_doc in deployment_docs:
        _add_node_once(
            dag,
            Node(
                id=deployment_doc.path,
                kind="deployment_doc",
                path=deployment_doc.path,
                attributes=deployment_doc_attributes(deployment_doc),
            ),
        )
    for runtime_state in runtime_states:
        _add_node_once(
            dag,
            Node(
                id=runtime_state.identifier,
                kind="runtime_state",
                path=None,
                attributes=runtime_state_attributes(runtime_state),
            ),
        )
    for verification_test in verification_tests:
        _add_node_once(
            dag,
            Node(
                id=verification_test.identifier,
                kind="verification_test",
                path=verification_test.expected_outcome.get("source")
                if isinstance(verification_test.expected_outcome, dict)
                else None,
                attributes=verification_test_attributes(verification_test),
            ),
        )

    existing_edges = {
        (edge.from_id, edge.to_id, edge.kind, _edge_attributes_key(edge.attributes))
        for edge in dag.edges
    }
    for from_id, to_id, kind, attributes in infer_deployment_edges(
        project_root,
        deployment_docs,
        runtime_states,
        verification_tests,
        list(impl_nodes),
        design_docs,
    ):
        if from_id not in dag.nodes or to_id not in dag.nodes:
            continue
        edge_key = (from_id, to_id, kind, _edge_attributes_key(attributes))
        if edge_key in existing_edges:
            continue
        dag.add_edge(Edge(from_id=from_id, to_id=to_id, kind=kind, attributes=attributes))
        existing_edges.add(edge_key)


def _attach_coverage_axes(dag: DAG, project_root: Path, settings: dict[str, Any]) -> None:
    lexicon_path = _jailed_project_path(project_root, str(settings.get("lexicon_file", "project_lexicon.yaml")))
    axes = extract_coverage_axes_from_lexicon(lexicon_path) if lexicon_path is not None else []
    for node in sorted(dag.nodes.values(), key=lambda item: item.id):
        if node.kind == "design_doc":
            axes.extend(extract_coverage_axes_from_design_doc(node))
    dag.coverage_axes = _dedupe_coverage_axes(axes)


def _dedupe_coverage_axes(axes: list[CoverageAxis]) -> list[CoverageAxis]:
    deduped: list[CoverageAxis] = []
    seen: set[tuple[str, tuple[str, ...], str, str]] = set()
    for axis in axes:
        key = (
            axis.axis_type,
            tuple(variant.id for variant in axis.variants),
            axis.source,
            axis.owner_section,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(axis)
    return deduped


def _extract_outputs(section: str) -> list[str]:
    match = OUTPUTS_RE.search(section)
    if not match:
        return []

    rest = match.group(1).strip()
    if rest:
        if rest.startswith("["):
            loaded = yaml.safe_load(rest)
            if isinstance(loaded, list):
                return [str(item) for item in loaded]
        return [item.strip().strip("'\"") for item in rest.split(",") if item.strip()]

    outputs: list[str] = []
    following = section[match.end() :]
    for line in following.splitlines():
        if not line.startswith((" ", "\t")) and line.strip():
            break
        item = line.strip()
        if item.startswith("- "):
            outputs.append(item[2:].strip().strip("'\""))
    return outputs


def _artifact_target_paths(artifact: dict[str, Any]) -> list[str]:
    targets: list[str] = []
    for key in ("path", "file", "output", "artifact_path", "value"):
        value = artifact.get(key)
        if isinstance(value, str) and _looks_like_project_path(value):
            targets.append(value)
        elif isinstance(value, list):
            targets.extend(str(item) for item in value if _looks_like_project_path(str(item)))
    return targets


def _expected_artifact_attributes(artifact: dict[str, Any]) -> dict[str, Any]:
    attributes: dict[str, Any] = {"source": "project_lexicon.yaml"}
    for key in EXPECTED_ARTIFACT_ATTRIBUTE_KEYS:
        if key in artifact:
            attributes[key] = artifact[key]
    return attributes


def _validate_design_doc_journey_attributes(node_id: str, attributes: dict[str, Any]) -> None:
    required_fields = {
        "runtime_constraints": ("capability", "required", "rationale"),
        "user_journeys": ("name", "criticality", "steps", "required_capabilities", "expected_outcome_refs"),
        "display_fields": ("field_id",),
        "presentation_specs": ("field_id",),
        "aggregation_policies": ("field_id",),
    }
    for key, required in required_fields.items():
        entries = attributes.get(key, [])
        if not isinstance(entries, list):
            warnings.warn(f"{node_id} {key} must be a list; ignoring validation", UserWarning, stacklevel=2)
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                warnings.warn(f"{node_id} {key}[{index}] must be a mapping", UserWarning, stacklevel=2)
                continue
            missing = [field for field in required if field not in entry]
            if missing:
                warnings.warn(
                    f"{node_id} {key}[{index}] missing required field(s): {', '.join(missing)}",
                    UserWarning,
                    stacklevel=2,
                )


def _design_doc_journey_entries(attributes: dict[str, Any]) -> list[dict[str, Any]]:
    return collect_structured_entries(attributes, "user_journeys")


def _design_doc_journey_names(attributes: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for journey in _design_doc_journey_entries(attributes):
        name = journey.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _plan_task_output_edge(dag: DAG, task_node_id: str, output: str) -> Edge | None:
    output_id = str(output).strip()
    if output_id.startswith(LEXICON_OUTPUT_PREFIX):
        if output_id not in dag.nodes:
            LOGGER.warning("plan task %s references unknown lexicon expected output: %s", task_node_id, output_id)
            return None
        return Edge(
            from_id=task_node_id,
            to_id=output_id,
            kind="produces",
            attributes=_lexicon_produces_attributes(dag.nodes[output_id]),
        )

    return Edge(from_id=task_node_id, to_id=_normalize_output_path(output_id), kind="produces")


def _lexicon_produces_attributes(expected_node: Node) -> dict[str, Any] | None:
    journey = expected_node.attributes.get("journey")
    if isinstance(journey, str) and journey:
        return {"journey": journey}
    return None


def _edge_attributes_key(attributes: dict[str, Any] | None) -> str:
    return repr(sorted((attributes or {}).items()))


def _resolve_design_dependency(
    dependency: Any,
    md_path: Path,
    project_root: Path,
    design_ids: set[str],
    aliases: dict[str, str],
) -> str | None:
    if isinstance(dependency, dict):
        dependency = dependency.get("path") or dependency.get("id") or dependency.get("node_id")
    if not isinstance(dependency, str) or not dependency.strip():
        return None

    value = dependency.strip()
    if value in design_ids:
        return value
    if value in aliases:
        return aliases[value]

    candidates = [
        _relative_id(_project_path(project_root, value), project_root),
        _relative_id((md_path.parent / value).resolve(), project_root),
    ]
    if not value.endswith(".md"):
        candidates.append(_relative_id((md_path.parent / f"{value}.md").resolve(), project_root))

    for candidate in candidates:
        if candidate in design_ids:
            return candidate
    return None


def _resolve_import_targets(
    import_ref: str,
    file_path: Path,
    project_root: Path,
    path_to_node: dict[Path, str],
    aliases: dict[str, list[str]],
) -> list[str]:
    """Resolve one import specifier to ALL its in-tree target node ids.

    Most languages have a single resolved target per specifier (Python module,
    Java FQN, C++ ``#include`` path), so this delegates to the singular
    ``_resolve_import_target`` and wraps its result. C# is the one intrinsically
    MULTI-target language: a ``using`` names a namespace that many files declare,
    so its ``.cs``-suffix branch resolves via the namespace reverse-index and may
    return several node ids. Dispatch is by the importing file's suffix (DATA),
    not a ``language ==`` core gate — adding a multi-target language is data.
    """
    if file_path.suffix == ".cs":
        return _resolve_csharp_import_targets(import_ref, file_path, path_to_node)
    single = _resolve_import_target(import_ref, file_path, project_root, path_to_node, aliases)
    return [single] if single else []


def _resolve_import_target(
    import_ref: str,
    file_path: Path,
    project_root: Path,
    path_to_node: dict[Path, str],
    aliases: dict[str, list[str]],
) -> str | None:
    # Java FQN specifiers (``com.x.Y`` / ``static com.x.Y.m`` / ``com.x.*`` /
    # ``package com.x``) are dispatched by the IMPORTING file's ``.java`` suffix
    # (DATA, not a ``language ==`` core branch) because their dotted shape
    # otherwise collides with Python's project-rooted dotted resolution. Java
    # types live under a source root (``src/main/java``), not the project root.
    if file_path.suffix == ".java":
        candidates = _java_import_candidates(import_ref, file_path, project_root, path_to_node)
        for candidate in candidates:
            resolved = _resolve_file_candidate(candidate, path_to_node)
            if resolved:
                return resolved
        return None

    # C++ ``#include`` specifiers are dispatched by the IMPORTING file's C/C++
    # suffix (DATA, not a ``language ==`` core branch). Resolution is PATH-based
    # (the specifier already carries its extension, e.g. ``fmt/core.h``), the key
    # divergence from Java's FQN→path synthesis: a quote-form include resolves
    # relative-to-file first, then via include roots; an angle-form include is
    # system/STL and produces no edge.
    if file_path.suffix in _CPP_SOURCE_SUFFIXES:
        for candidate in _cpp_include_candidates(import_ref, file_path, project_root, path_to_node):
            resolved = _resolve_file_candidate(candidate, path_to_node)
            if resolved:
                return resolved
        return None

    candidates: list[Path] = []
    if _is_js_relative_specifier(import_ref):
        # JS/TS relative: ``./foo`` / ``../foo`` — resolve against the file dir
        # exactly as before (a path with a separator after the dots).
        candidates.append((file_path.parent / import_ref).resolve())
    elif import_ref.startswith("."):
        # Python relative: ``.b`` / ``..pkg.x`` / ``.`` — leading dots select a
        # package directory (1 dot = current package, 2 = parent, …) and the
        # dotted remainder maps to a sub-path. Distinct from JS ``./`` because
        # Python uses ``.`` as the component separator, so ``pkg/.b`` (the old
        # JS-style join) never matched ``pkg/b.py``.
        candidates.extend(_python_relative_candidates(import_ref, file_path))
    elif import_ref.startswith("/"):
        candidates.append((project_root / import_ref.lstrip("/")).resolve())
    else:
        candidates.extend(_alias_candidates(import_ref, project_root, aliases))
        candidates.append((project_root / import_ref).resolve())
        # Absolute dotted module specifier (``pkg.c`` / ``a.b.c``): also try the
        # dotted→path mapping rooted at the project, so a Python absolute import
        # resolves to ``pkg/c.py`` (``__init__.py`` handled downstream). The
        # plain join above keeps ``pkg/sub`` directory-style specifiers working.
        if "." in import_ref:
            candidates.append((project_root / Path(*import_ref.split("."))).resolve())

    for candidate in candidates:
        resolved = _resolve_file_candidate(candidate, path_to_node)
        if resolved:
            return resolved
    return None


def _is_js_relative_specifier(import_ref: str) -> bool:
    """True for JS/TS relative specifiers (``./x`` / ``../x`` / ``.`` / ``..``).

    The discriminator is purely the SHAPE of the specifier (data), not a
    language flag: JS relative imports put a path separator after the leading
    dots (or are the bare ``.`` / ``..`` directory refs), whereas Python
    relative imports use ``.`` as the module-component separator (``.b``,
    ``..pkg.mod``). Keeping the JS branch byte-identical preserves the existing
    TS/JS edge behavior.
    """

    if import_ref in (".", ".."):
        return True
    return import_ref.startswith("./") or import_ref.startswith("../")


def _python_relative_candidates(import_ref: str, file_path: Path) -> list[Path]:
    """Resolve a Python relative import specifier to filesystem candidates.

    Mirrors Python's own relative-import semantics: ``leading_dots`` counts the
    package levels (1 = the importing file's package == its directory, 2 = the
    parent package, …); the remaining dotted name becomes sub-directories.
    ``_resolve_file_candidate`` then appends the real suffix / ``__init__.py``.
    """

    leading_dots = len(import_ref) - len(import_ref.lstrip("."))
    remainder = import_ref[leading_dots:]

    # 1 dot → current package dir (the file's own directory); each extra dot
    # walks one package up.
    base = file_path.parent
    for _ in range(leading_dots - 1):
        base = base.parent

    if not remainder:
        return [base.resolve()]
    return [(base / Path(*remainder.split("."))).resolve()]


#: Conventional Java/JVM source-root segment chains (Maven/Gradle). A type whose
#: FQN is ``com.x.Y`` lives at ``<root>/com/x/Y.java`` under one of these roots.
_JAVA_SOURCE_ROOT_SEGMENTS = (
    ("src", "main", "java"),
    ("src", "test", "java"),
    ("src", "main", "kotlin"),
    ("src", "test", "kotlin"),
)


def _java_source_roots(project_root: Path, path_to_node: dict[Path, str]) -> list[Path]:
    """Return candidate Java source roots (deepest-first), derived from DATA.

    Built from the actual node file-set rather than hard-coded paths: every
    ``…/src/main/java`` (etc.) prefix that some node file sits under becomes a
    root, plus the project root itself as a last resort (flat layouts / default
    package). Deeper roots are tried first so ``src/main/java`` wins over the
    project root when both could match.
    """
    roots: dict[str, Path] = {}
    for file_path in path_to_node:
        parts = file_path.parts
        for segments in _JAVA_SOURCE_ROOT_SEGMENTS:
            idx = _find_segment_chain(parts, segments)
            if idx is not None:
                root = Path(*parts[: idx + len(segments)])
                roots[str(root)] = root
    ordered = sorted(roots.values(), key=lambda path: len(path.parts), reverse=True)
    ordered.append(project_root.resolve())
    return ordered


#: Java ``package`` declaration — the SHARED :data:`_SHARED_JAVA_PACKAGE_RE`
#: (single source of truth in ``codd.parsing._shared``, also used by the scanner's
#: ``_imports_java`` classifier and the builder's fallback specifier extractor), so
#: the "what is a package line" grammar cannot drift across the parse layers. Used
#: to derive (source-root, fqn-prefix) pairs from the node file-set so a tree
#: SCOPED INSIDE a package (``com/google/common`` as the project root) resolves
#: without a double package prefix.
_JAVA_PACKAGE_DECL_RE = _SHARED_JAVA_PACKAGE_RE


def _java_root_prefix_pairs(
    project_root: Path, path_to_node: dict[Path, str]
) -> list[tuple[Path, tuple[str, ...]]]:
    """Derive ``(source_root, fqn_prefix)`` pairs for Java FQN→path resolution.

    GENERIC FIX 2c. The source root is the directory under which a type's FQN
    resolves to ``<root>/<fqn-as-path>.java``. We infer it from DATA by matching
    each ``.java`` node's DECLARED package against its on-disk directory:

    * Conventional ``src/main/java/com/a/A.java`` (package ``com.a``) → the dir's
      trailing ``com/a`` matches the package fully, so root = ``…/src/main/java``
      and prefix = ``()`` (the FQN resolves whole). [no behaviour change]
    * Scoped-INSIDE ``<root>/base/Preconditions.java`` (package
      ``com.google.common.base``) → only the trailing ``base`` matches the dir, so
      root = ``<root>`` and prefix = ``("com","google","common")``. An import of
      ``com.google.common.base.X`` then has its prefix stripped → ``base/X.java``
      under ``<root>`` (no double ``com/google/common`` prefix → edges form).

    A non-empty prefix is the novel case; ``prefix == ()`` reproduces the existing
    root behaviour. Pairs are de-duplicated and ordered deepest-root-first so a
    conventional root still wins when several could match.
    """
    pairs: dict[tuple[str, tuple[str, ...]], tuple[Path, tuple[str, ...]]] = {}
    for file_path in path_to_node:
        if file_path.suffix != ".java":
            continue
        try:
            content = _read_source_text(file_path)
        except OSError:
            continue
        match = _JAVA_PACKAGE_DECL_RE.search(content)
        if not match:
            continue
        package_parts = tuple(part for part in match.group(1).split(".") if part)
        if not package_parts:
            continue
        dir_parts = file_path.parent.parts
        # Longest common SUFFIX between the file's on-disk dir and the package.
        k = 0
        while (
            k < len(package_parts)
            and k < len(dir_parts)
            and dir_parts[len(dir_parts) - 1 - k] == package_parts[len(package_parts) - 1 - k]
        ):
            k += 1
        root = Path(*dir_parts[: len(dir_parts) - k]) if k else file_path.parent
        prefix = package_parts[: len(package_parts) - k]
        pairs[(str(root), prefix)] = (root.resolve(), prefix)
    return sorted(
        pairs.values(),
        key=lambda item: (len(item[0].parts), len(item[1])),
        reverse=True,
    )


def _find_segment_chain(parts: tuple[str, ...], chain: tuple[str, ...]) -> int | None:
    """Return the start index where ``chain`` appears contiguously in ``parts``."""
    if not chain:
        return None
    for start in range(len(parts) - len(chain) + 1):
        if parts[start : start + len(chain)] == chain:
            return start
    return None


#: Process-lifetime cache of the COMBINED Java ``(source_root, fqn_prefix)`` pairs,
#: keyed by the IDENTITY + size of ``path_to_node`` (guarded by ``len`` against
#: id-reuse after GC) + the project root. ``_add_import_edges`` /
#: ``_add_tested_by_edges`` build a fresh ``path_to_node`` and reuse it across every
#: import in their loop, so deriving the pairs ONCE per DAG-build phase — instead of
#: re-reading every ``.java`` file's package for EVERY import — turns an
#: O(files × imports) blow-up (which made Guava-scale builds crawl) back into O(files).
_JAVA_RESOLUTION_PAIRS_CACHE: dict[
    tuple[int, int, str], list[tuple[Path, tuple[str, ...]]]
] = {}


def _java_resolution_pairs(
    project_root: Path, path_to_node: dict[Path, str]
) -> list[tuple[Path, tuple[str, ...]]]:
    """Combined, de-duplicated Java resolution pairs (built once per build, cached).

    Prefix-bearing pairs (the scoped-inside fix) first, then the bare
    ``_java_source_roots`` (prefix == (), conventional layouts / default-package
    files), de-duplicated. Cached so the per-file package scan is paid once.
    """
    key = (id(path_to_node), len(path_to_node), str(project_root))
    cached = _JAVA_RESOLUTION_PAIRS_CACHE.get(key)
    if cached is not None:
        return cached

    root_prefixes = _java_root_prefix_pairs(project_root, path_to_node)
    bare_roots = [(root, ()) for root in _java_source_roots(project_root, path_to_node)]
    seen_pairs: set[tuple[str, tuple[str, ...]]] = set()
    pairs: list[tuple[Path, tuple[str, ...]]] = []
    for root, prefix in [*root_prefixes, *bare_roots]:
        pair_key = (str(root), prefix)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        pairs.append((root, prefix))

    _JAVA_RESOLUTION_PAIRS_CACHE[key] = pairs
    return pairs


def _java_import_candidates(
    import_ref: str,
    file_path: Path,
    project_root: Path,
    path_to_node: dict[Path, str],
) -> list[Path]:
    """Map a Java specifier to filesystem candidates under the source roots.

    Handles the four shapes emitted by the Java specifier extractor:

    * ``package com.x`` → the file's OWN package dir, so same-package implicit
      references (Java needs no import for siblings) yield edges to the package's
      other files (the caller skips the self-edge).
    * ``com.x.*`` (wildcard) → the package directory; the caller links to the
      in-package files found there (or skips cleanly when none are nodes).
    * ``static com.x.Y.m`` → the owning class file ``com/x/Y.java`` (member
      ``m`` stripped).
    * ``com.x.Y`` (normal) → ``com/x/Y.java``.

    ``_resolve_file_candidate`` appends the real ``.java`` suffix once a directory
    candidate is produced, so package/wildcard dirs resolve to a sibling file.

    GENERIC FIX 2c: resolution is rooted at ``(source_root, fqn_prefix)`` pairs
    derived from the file-set's package declarations, so a tree SCOPED INSIDE a
    package (``com/google/common`` as the root) resolves with its package prefix
    stripped (no double-prefix). The bare ``_java_source_roots`` (prefix == ()) is
    folded in as the fallback, preserving conventional-layout behaviour.
    """
    pairs = _java_resolution_pairs(project_root, path_to_node)

    if import_ref.startswith("package "):
        # PRECISION: a ``package`` line is a DECLARATION, not a written import.
        # Synthesizing an edge to every same-package sibling is imprecise (Java
        # needs no import for siblings, but not every sibling is referenced) AND
        # explosive — O(package_size²) edges per package, which on Guava-scale
        # repos produced >400k spurious edges. We emit only REAL import edges, so
        # a ``package`` line contributes none. (Same-package files reached only by
        # an implicit reference rely on the reachability layer's roots, not a
        # fabricated import edge.) The package declaration is still READ — by
        # ``_java_root_prefix_pairs`` — to derive source roots.
        return []

    if import_ref.endswith(".*"):
        package = import_ref[:-2].strip()
        return _java_package_dir_candidates(package, pairs)

    fqn = import_ref
    if fqn.startswith("static "):
        # ``static com.x.Y.member`` → owning class ``com.x.Y`` (drop the member).
        fqn = fqn[len("static "):].strip()
        parts = fqn.split(".")
        if len(parts) >= 2:
            fqn = ".".join(parts[:-1])

    parts = tuple(part for part in fqn.split(".") if part)
    if not parts:
        return []
    candidates: list[Path] = []
    for root, prefix in pairs:
        remainder = _strip_fqn_prefix(parts, prefix)
        if remainder is None:
            continue
        candidates.append((root / Path(*remainder)).resolve())
    return candidates


def _strip_fqn_prefix(
    parts: tuple[str, ...], prefix: tuple[str, ...]
) -> tuple[str, ...] | None:
    """Strip ``prefix`` from the front of ``parts`` (the FQN), or ``None``.

    ``prefix == ()`` returns ``parts`` unchanged (conventional root). A non-empty
    prefix returns the remainder only when ``parts`` actually starts with it (so a
    scoped-inside root contributes a candidate only for FQNs in its package);
    otherwise ``None`` (this pair does not apply → no spurious candidate).
    """
    if not prefix:
        return parts
    if parts[: len(prefix)] == prefix and len(parts) > len(prefix):
        return parts[len(prefix):]
    return None


def _java_package_dir_candidates(
    package: str, pairs: list[tuple[Path, tuple[str, ...]]]
) -> list[Path]:
    parts = tuple(part for part in package.split(".") if part)
    if not parts:
        return []
    candidates: list[Path] = []
    for root, prefix in pairs:
        # Strip the root's package prefix (scoped-inside) before mapping the
        # package to a directory; ``prefix == ()`` is the conventional case.
        remainder = _strip_package_prefix(parts, prefix)
        if remainder is None:
            continue
        package_dir = (root / Path(*remainder)).resolve() if remainder else root.resolve()
        # List the package dir's in-tree files as candidates (same-package /
        # wildcard linkage). ``_resolve_file_candidate`` matches exact node paths,
        # so we hand it each existing ``.java`` file directly.
        for node_path in _sorted_java_dir_files(package_dir):
            candidates.append(node_path)
    return candidates


def _strip_package_prefix(
    parts: tuple[str, ...], prefix: tuple[str, ...]
) -> tuple[str, ...] | None:
    """Strip ``prefix`` from a PACKAGE path (like :func:`_strip_fqn_prefix`).

    Differs only in allowing an EXACT match (package == prefix → ``()``), because
    a ``package com.google.common`` line under a root scoped at exactly that
    package legitimately refers to the root directory itself.
    """
    if not prefix:
        return parts
    if parts[: len(prefix)] == prefix:
        return parts[len(prefix):]
    return None


def _sorted_java_dir_files(package_dir: Path) -> list[Path]:
    if not package_dir.is_dir():
        return []
    return sorted(
        child.resolve()
        for child in package_dir.iterdir()
        if child.is_file() and child.suffix == ".java"
    )


#: C/C++ source/header suffixes whose ``#include`` directives carry the intra-tree
#: dependency graph. Used to suffix-dispatch the PATH-based resolver branch (DATA,
#: not a ``language ==`` core gate). Kept in sync with the ``.h``/``.cc``/… keys of
#: ``_SUFFIX_SPECIFIER_EXTRACTORS``.
_CPP_SOURCE_SUFFIXES = frozenset({".h", ".hpp", ".hh", ".cc", ".cpp", ".cxx"})


def _cpp_include_candidates(
    import_ref: str,
    file_path: Path,
    project_root: Path,
    path_to_node: dict[Path, str],
) -> list[Path]:
    """Map a C++ ``#include`` specifier to filesystem candidates (PATH-based).

    The specifier is marker-prefixed by ``_extract_cpp_include_specifiers``:

    * ``angle:vector`` (``#include <vector>``) → system/STL: NO candidates, so no
      edge forms (mirrors Java ``java.*`` producing no edge).
    * ``quote:fmt/core.h`` (``#include "fmt/core.h"``) → local header. The path
      ALREADY has its extension, so there is NO suffix synthesis (the divergence
      from Java's FQN→path mapping). Resolution order:
        1. relative to the including file's directory (``file.parent / spec``);
        2. each conventional include root (``include``/``src``/``inc``) under the
           project tree, located by walking up from the including file;
        3. the parent directory of every header node already in the file-set
           (harvested from DATA), so unconventional include roots still resolve.

    ``_resolve_file_candidate`` matches exact node paths first, so a fully-pathed
    candidate (``…/include/fmt/core.h``) resolves directly to its node.
    """
    if import_ref.startswith(_CPP_ANGLE_SPECIFIER):
        return []
    if import_ref.startswith(_CPP_QUOTE_SPECIFIER):
        spec = import_ref[len(_CPP_QUOTE_SPECIFIER):]
    else:
        # Defensive: an unmarked specifier (e.g. a future extractor) is treated
        # as a quote-form local include.
        spec = import_ref
    spec = spec.strip()
    if not spec:
        return []

    # GENERIC FIX 3: ONE shared candidate generator (relative-to-file →
    # conventional roots → PROJECT ROOT → harvested header-node dirs). The
    # builder's data-source-specific augmentation (header-node parent dirs from
    # the node file-set, so an exotic include root still resolves) is passed as
    # ``extra_roots``. The scanner-CEG resolver calls the SAME generator, so the
    # two cannot drift (the LevelDB 59%-edge-loss class).
    extra_roots = tuple(_cpp_header_root_dirs(path_to_node))
    return cpp_include_candidate_paths(spec, file_path, project_root, extra_roots)


def _cpp_header_root_dirs(path_to_node: dict[Path, str]) -> list[Path]:
    """Candidate include roots harvested from header nodes in the file-set.

    For a header node ``…/include/fmt/core.h`` whose include path is ``fmt/core.h``
    the include ROOT is ``…/include``. We cannot know the split a priori, so we
    offer each header's parent AND grandparent dirs as roots; the joined
    candidate only resolves when it matches a real node path, so over-offering is
    harmless (no false edges).
    """
    roots: dict[str, Path] = {}
    for node_path in path_to_node:
        if node_path.suffix not in _CPP_HEADER_SUFFIXES:
            continue
        for ancestor in (node_path.parent, node_path.parent.parent):
            resolved = ancestor.resolve()
            roots[str(resolved)] = resolved
    return sorted(roots.values(), key=lambda path: len(path.parts), reverse=True)


#: C/C++ header suffixes (subset of ``_CPP_SOURCE_SUFFIXES``) used to harvest
#: include-root directories from the node file-set.
_CPP_HEADER_SUFFIXES = frozenset({".h", ".hpp", ".hh"})


# ─────────────────────────────────────────────────────────────────────────────
# C# NAMESPACE reverse-index resolution (the novel mechanism for this language).
#
# C# is the third structural model after Java (FQN→path synthesis) and C++
# (PATH-based include). The divergence: a C# ``using`` names a NAMESPACE, and a
# namespace is NOT directory-tied — ``namespace Dapper;`` is declared by many
# files spread across different directories (Dapper/, Dapper.SqlBuilder/, …).
# There is no path to synthesize. So resolution is two-phase:
#   (1) a first pass over the file-set builds a namespace→declaring-files reverse
#       index (each .cs file's declared ``namespace`` lines → that file);
#   (2) a ``using Dapper.X`` resolves to the files declaring ``namespace
#       Dapper.X`` (EXACT namespace match), which is a SET of files, not one.
# Because one ``using`` legitimately depends on every file of the target
# namespace, this is the one language whose resolution is intrinsically
# multi-target (handled by ``_resolve_import_targets`` plural).
# ─────────────────────────────────────────────────────────────────────────────

#: C# namespace declaration — both file-scoped (``namespace X.Y;``) and block
#: (``namespace X.Y {`` / ``namespace X.Y`` then ``{`` on the next line) forms.
#: The SHARED :data:`_SHARED_CSHARP_NAMESPACE_RE` (single source of truth in
#: ``codd.parsing._shared``, also used by the scanner's ``_imports_csharp``
#: classifier), so the namespace grammar cannot drift across the parse layers.
_CSHARP_NAMESPACE_DECL_RE = _SHARED_CSHARP_NAMESPACE_RE

#: Cap on how many files a SINGLE ``using`` may resolve to, so a using of a very
#: large namespace cannot explode the edge count pathologically. When a namespace
#: is declared by more files than this, we keep the edges deterministic (sorted)
#: and truncate; the WARN-level reachability layer still sees a connected node.
#: Generous enough that real same-namespace fan-out (Dapper declares its core
#: namespace across ~dozens of files) is preserved.
_CSHARP_NAMESPACE_FANOUT_CAP = 64

#: Process-lifetime cache of the namespace reverse-index, keyed by the IDENTITY +
#: size of the ``path_to_node`` map. ``_add_import_edges`` / ``_add_tested_by_edges``
#: each build a fresh ``path_to_node`` and reuse it across every import in their
#: loop, so caching by ``id()`` (guarded by ``len()`` against id-reuse after GC)
#: builds the index ONCE per DAG-build phase instead of per-using.
_CSHARP_NS_INDEX_CACHE: dict[tuple[int, int], dict[str, list[str]]] = {}


def _csharp_namespace_index(path_to_node: dict[Path, str]) -> dict[str, list[str]]:
    """Return the namespace→declaring-node-ids reverse-index (built once, cached).

    First pass over the .cs file-set: every ``namespace X.Y`` declared in a file
    (file-scoped OR block form) maps that namespace to the file's node id. A file
    may declare multiple namespaces; a namespace may be declared by many files
    (the whole point — namespaces are not directory-tied). Node-id lists are kept
    sorted for deterministic edge output.
    """
    key = (id(path_to_node), len(path_to_node))
    cached = _CSHARP_NS_INDEX_CACHE.get(key)
    if cached is not None:
        return cached

    index: dict[str, set[str]] = {}
    for file_path, node_id in path_to_node.items():
        if file_path.suffix != ".cs":
            continue
        try:
            content = _read_source_text(file_path)
        except OSError:
            continue
        for namespace in _CSHARP_NAMESPACE_DECL_RE.findall(content):
            index.setdefault(namespace, set()).add(node_id)

    materialized = {ns: sorted(ids) for ns, ids in index.items()}
    _CSHARP_NS_INDEX_CACHE[key] = materialized
    return materialized


def _csharp_using_namespaces(import_ref: str) -> list[str]:
    """Candidate namespaces to look up for one ``using`` specifier (most-specific first).

    * plain / global / alias ``using Dapper.X`` → ``["Dapper.X"]`` (exact).
    * ``static Dapper.SqlMapper`` → ``["Dapper.SqlMapper", "Dapper"]``: a
      ``using static`` targets a TYPE (``Dapper.SqlMapper``), whose declaring file
      lives in the type's OWNING namespace (``Dapper``). We try the full path as a
      namespace first (harmless if it is not one — just no match), then the parent
      namespace (drop the type segment), which is the real resolution.
    """
    spec = import_ref
    is_static = spec.startswith(_CSHARP_STATIC_SPECIFIER)
    if is_static:
        spec = spec[len(_CSHARP_STATIC_SPECIFIER):].strip()
    if not spec:
        return []
    candidates = [spec]
    if is_static:
        parent = spec.rsplit(".", 1)[0] if "." in spec else ""
        if parent and parent != spec:
            candidates.append(parent)
    return candidates


def _resolve_csharp_import_targets(
    import_ref: str,
    file_path: Path,
    path_to_node: dict[Path, str],
) -> list[str]:
    """Resolve one C# ``using`` to the node ids declaring its namespace (EXACT).

    Sub-namespace handling: resolution is by EXACT namespace match only. A
    ``using Dapper`` resolves to files declaring exactly ``namespace Dapper`` — it
    does NOT transitively pull in ``Dapper.Tests`` / ``Dapper.SqlBuilder`` files.
    This is both correct (a parent-namespace using does not import child
    namespaces in C#; each child needs its own ``using``) and the primary
    explosion guard (no namespace-prefix fan-out). For a ``using static`` the
    type's owning namespace is the fallback candidate (see
    ``_csharp_using_namespaces``); the first candidate that matches the index
    wins, so a static import does not double-count.

    Secondary explosion guard: a single using that matches a very large namespace
    is truncated at ``_CSHARP_NAMESPACE_FANOUT_CAP`` (deterministic, sorted).
    """
    index = _csharp_namespace_index(path_to_node)
    for namespace in _csharp_using_namespaces(import_ref):
        node_ids = index.get(namespace)
        if node_ids:
            return node_ids[:_CSHARP_NAMESPACE_FANOUT_CAP]
    return []


def _infer_test_targets(
    test_path: Path,
    project_root: Path,
    path_to_node: dict[Path, str],
    aliases: dict[str, list[str]],
) -> set[str]:
    targets: set[str] = set()

    for import_ref in _extract_test_imports(test_path):
        resolved = _resolve_import_targets(import_ref, test_path, project_root, path_to_node, aliases)
        if not resolved and "." in import_ref and not import_ref.startswith("."):
            # Python absolute-dotted fallback (non-C#: the plural resolver returns
            # at most one for those). C# usings already resolve via the namespace
            # index inside ``_resolve_import_targets``, so this never double-fires.
            python_target = _resolve_python_import_target(import_ref, project_root, path_to_node)
            if python_target:
                resolved = [python_target]
        targets.update(resolved)

    convention_key = _test_convention_key(test_path, project_root)
    if convention_key:
        targets.update(_match_impl_by_convention(convention_key, path_to_node))
        for candidate in _convention_path_candidates(test_path, project_root, convention_key):
            target_id = _resolve_file_candidate(candidate, path_to_node)
            if target_id:
                targets.add(target_id)

    return targets


def _read_source_text(file_path: Path) -> str:
    """Read a source file as text with a leading BOM stripped (GENERIC FIX 4).

    Every builder-side parse of source TEXT (import-specifier extraction, the C#
    namespace reverse-index) goes through here so a UTF-8/UTF-16 BOM on line 1
    can never orphan a first-line declaration (``namespace``/``package``/a line-1
    ``import``). Generic — not a per-language branch.
    """

    return strip_bom(file_path.read_text(encoding="utf-8", errors="ignore"))


def _extract_python_import_specifiers(file_path: Path) -> list[str]:
    """Return raw Python import specifiers (relative dots preserved) via AST.

    Dispatches to the registry's Python ``source`` backend
    (:class:`codd.parsing.PythonAstExtractor`) so the SAME stdlib-``ast``
    extraction that the scanner uses produces the DAG's specifiers — including
    relative imports (``.b`` / ``from . import d`` / ``..pkg.x``) that the old
    line-anchored regex (a ``from ([A-Za-z_]…)`` pattern that could not match a
    leading-dot module) silently dropped. Selection is registry-DATA-driven
    (``get_extractor``), not a ``language ==`` branch.
    """

    from codd.parsing import get_extractor

    content = _read_source_text(file_path)
    return get_extractor("python", "source").extract_import_specifiers(content)


# Regex fallback for Java ``import`` / ``package`` specifiers, used only when the
# tree-sitter-java binding is unavailable (otherwise the registry backend's AST
# extractor is preferred). The SHARED grammar regexes (single source of truth in
# ``codd.parsing._shared``, also used by the scanner's ``_imports_java``
# classifier) emit the SHAPES ``treesitter._extract_java_import_specifiers`` does
# (``static`` keyword + ``.*`` wildcard + ``package`` line preserved), so the Java
# resolver branch is agnostic to which extractor produced the specifier — and the
# grammar cannot drift across the parse layers.
_JAVA_IMPORT_SPECIFIER_RE = _SHARED_JAVA_IMPORT_RE
_JAVA_PACKAGE_SPECIFIER_RE = _SHARED_JAVA_PACKAGE_RE


def _extract_java_import_specifiers(file_path: Path) -> list[str]:
    """Return raw Java ``import``/``package`` specifiers for DAG edge building.

    Prefers the registry's Java ``source`` backend (tree-sitter-java) so the SAME
    extraction the scanner uses produces the DAG specifiers; degrades to a regex
    when the binding is absent. Either way the SHAPES (``static …`` / ``….*`` /
    ``package …``) match, so ``_resolve_import_target``'s Java branch — dispatched
    by the ``.java`` suffix (DATA), not a ``language ==`` core branch — resolves
    them identically. Mirrors ``_extract_python_import_specifiers``.
    """

    from codd.parsing import get_extractor

    content = _read_source_text(file_path)
    specifiers = get_extractor("java", "source").extract_import_specifiers(content)
    if specifiers:
        return specifiers
    # Fallback: tree-sitter-java unavailable → RegexExtractor returned []. Recover
    # the same specifier shapes from a line regex so Java edges still form.
    fallback: list[str] = []
    package_match = _JAVA_PACKAGE_SPECIFIER_RE.search(content)
    if package_match:
        fallback.append(f"package {package_match.group(1)}")
    for static_kw, name in _JAVA_IMPORT_SPECIFIER_RE.findall(content):
        if name.endswith(".*"):
            fallback.append(name)
        elif static_kw:
            fallback.append(f"static {name}")
        else:
            fallback.append(name)
    return fallback


# C++ ``#include`` directives. The DAG resolver needs to know quote-form
# (``"…"`` — local, relative-first) vs angle-form (``<…>`` — system/STL, no
# edge), so the extractor preserves that distinction by prefixing a marker:
#   ``"fmt/core.h"`` → ``quote:fmt/core.h``
#   ``<vector>``     → ``angle:vector``
# Built-in regex (NOT routed through the registry): tree-sitter-cpp is not
# installed, and ``RegexExtractor.extract_import_specifiers`` returns ``[]`` for
# C++, so a self-contained regex is the source of these specifiers. The marker
# is stripped by the resolver's ``.suffix``-dispatched C++ branch.
_CPP_QUOTE_SPECIFIER = "quote:"
_CPP_ANGLE_SPECIFIER = "angle:"
#: The SHARED ``#include`` grammar (single source of truth in
#: ``codd.parsing._shared``, also used by the scanner's ``_imports_cpp``
#: classifier), so the quote/angle grammar cannot drift across the parse layers.
_CPP_INCLUDE_RE = _SHARED_CPP_INCLUDE_RE


def _extract_cpp_include_specifiers(file_path: Path) -> list[str]:
    """Return raw C++ ``#include`` specifiers (quote/angle-marked) for the DAG.

    Mirrors ``_extract_java_import_specifiers`` in role (suffix-dispatched raw
    specifier extraction) but uses a built-in regex because tree-sitter-cpp is
    absent. The quote/angle form is carried as a marker prefix so the
    PATH-based resolver can apply the right rule: quote-form resolves
    relative-to-file then via include roots; angle-form is system/STL and forms
    no edge (analogous to Java ``java.*`` producing no edge).
    """

    content = _read_source_text(file_path)
    specifiers: list[str] = []
    for quote_target, angle_target in _CPP_INCLUDE_RE.findall(content):
        if quote_target:
            specifiers.append(f"{_CPP_QUOTE_SPECIFIER}{quote_target}")
        elif angle_target:
            specifiers.append(f"{_CPP_ANGLE_SPECIFIER}{angle_target}")
    return specifiers


# C# ``using`` directives. Unlike C++ ``#include`` (path) or Java FQN→path, a C#
# ``using`` names a NAMESPACE, which is NOT directory-tied — ``namespace Dapper;``
# is declared across files in different dirs. So the resolver needs a
# namespace→declaring-files reverse-index (built once over the file-set), not a
# path probe. The extractor's job is just to surface the raw using forms:
#   ``using X.Y;``              → ``X.Y``
#   ``using static X.Y.Member;``→ ``static X.Y.Member``  (resolver drops Member)
#   ``using Alias = X.Y;``      → ``X.Y``  (alias name is irrelevant to edges)
#   ``global using X.Y;``       → ``X.Y``
# Built-in regex (NOT routed through the registry): tree-sitter-c-sharp is NOT
# installed, and ``RegexExtractor.extract_import_specifiers`` returns ``[]`` for
# C#, so a self-contained regex is the source of these specifiers (mirrors the
# C++ precedent of deferring tree-sitter wiring). The ``static`` marker is the
# only shape distinction the resolver needs.
_CSHARP_STATIC_SPECIFIER = "static "
#: The SHARED ``using`` grammar (single source of truth in
#: ``codd.parsing._shared``, also used by the scanner's ``_imports_csharp``
#: classifier), so the using grammar cannot drift across the parse layers. The
#: ``static`` keyword is the capturing group(1); the namespace is group(2).
_CSHARP_USING_RE = _SHARED_CSHARP_USING_RE


def _extract_csharp_import_specifiers(file_path: Path) -> list[str]:
    """Return raw C# ``using`` specifiers (static-marked) for the DAG.

    Mirrors ``_extract_cpp_include_specifiers`` / ``_extract_java_import_specifiers``
    in role (suffix-dispatched raw specifier extraction) but uses a built-in
    regex because tree-sitter-c-sharp is absent. ``using static X.Y.Member`` is
    surfaced with a ``static `` prefix so the NAMESPACE-index resolver knows to
    also try the parent namespace (the member's owning type's namespace); plain /
    global / alias usings are surfaced as the bare imported namespace.
    """

    content = _read_source_text(file_path)
    specifiers: list[str] = []
    for static_kw, namespace in _CSHARP_USING_RE.findall(content):
        if static_kw:
            specifiers.append(f"{_CSHARP_STATIC_SPECIFIER}{namespace}")
        else:
            specifiers.append(namespace)
    return specifiers


#: Suffix → raw-specifier extractor (DATA dispatch). A source file whose language
#: carries its intra-tree dependency graph in DOTTED specifiers (Python modules,
#: Java FQNs, C# namespaces) or ``#include`` directives (C/C++) resolves edges
#: from these, instead of the builder's quoted-string ``extract_imports`` seam
#: (JS/TS ``from '…'`` / ``require('…')``). Adding a language here is pure data —
#: no core ``if language ==`` branch.
_SUFFIX_SPECIFIER_EXTRACTORS: dict[str, "Callable[[Path], list[str]]"] = {
    ".py": _extract_python_import_specifiers,
    ".java": _extract_java_import_specifiers,
    ".h": _extract_cpp_include_specifiers,
    ".hpp": _extract_cpp_include_specifiers,
    ".hh": _extract_cpp_include_specifiers,
    ".cc": _extract_cpp_include_specifiers,
    ".cpp": _extract_cpp_include_specifiers,
    ".cxx": _extract_cpp_include_specifiers,
    ".cs": _extract_csharp_import_specifiers,
}


def _extract_impl_imports(file_path: Path) -> list[str]:
    """Return raw import specifiers for an implementation file.

    Python and Java impl files go through their registry-backed specifier
    extractors (the same path test files use) so impl→impl import edges form for
    them — the core of the fix. Every other language keeps the existing
    quoted-specifier extractor (``extract_imports``: JS/TS ``from '…'`` /
    ``require('…')``), unchanged. Dispatch is by file suffix (DATA).
    """

    extractor = _SUFFIX_SPECIFIER_EXTRACTORS.get(file_path.suffix)
    if extractor is not None:
        return extractor(file_path)
    return extract_imports(file_path)


def _extract_test_imports(file_path: Path) -> list[str]:
    imports = extract_imports(file_path)
    extractor = _SUFFIX_SPECIFIER_EXTRACTORS.get(file_path.suffix)
    if extractor is None:
        return imports

    # Registry-backed dotted specifiers (Python relative imports / Java FQNs)
    # combined with the quoted-specifier pass above so a polyglot test file keeps
    # both seams' results.
    return [*imports, *extractor(file_path)]


def _resolve_python_import_target(import_ref: str, project_root: Path, path_to_node: dict[Path, str]) -> str | None:
    module_path = (project_root / import_ref.replace(".", "/")).resolve()
    resolved = _resolve_file_candidate(module_path, path_to_node)
    if resolved:
        return resolved

    init_path = module_path / "__init__.py"
    return path_to_node.get(init_path)


#: ESM/TS extension-swap map: now the SHARED :data:`ESM_EXTENSION_SWAP` (single
#: source of truth in ``codd.parsing._shared``), so the builder edge resolver and
#: the scanner/CEG resolver swap ``.js``→``.ts`` IDENTICALLY (no drift). Resolution
#: tries these ONLY as a last-resort fallback (after exact-match and bare
#: suffix-append both fail), so a real ``./foo.js`` target still wins by exact
#: match — JS projects with real ``.js`` files are unaffected.
_ESM_EXTENSION_SWAP = ESM_EXTENSION_SWAP


def _resolve_file_candidate(candidate: Path, path_to_node: dict[Path, str]) -> str | None:
    if candidate in path_to_node:
        return path_to_node[candidate]

    suffixes = sorted({path.suffix for path in path_to_node})
    for suffix in suffixes:
        suffixed = Path(f"{candidate}{suffix}")
        if suffixed in path_to_node:
            return path_to_node[suffixed]

    for suffix in suffixes:
        indexed = candidate / f"index{suffix}"
        if indexed in path_to_node:
            return path_to_node[indexed]
    init_file = candidate / "__init__.py"
    if init_file in path_to_node:
        return path_to_node[init_file]

    # FALLBACK (only after exact-match + suffix-append + index/__init__ all
    # failed): the specifier carries an emitted ESM extension (``.js``/…) that
    # should resolve to a ``.ts`` SOURCE file. Swap the emitted suffix for each
    # candidate source suffix and retry both the file form (``./types.js`` →
    # ``types.ts``) and the directory-index form (``./foo.js`` → ``foo/index.ts``).
    source_suffixes = _ESM_EXTENSION_SWAP.get(candidate.suffix)
    if source_suffixes:
        # Strip ONLY the trailing emitted suffix as a string so inner dots are
        # preserved (``types.test.js`` → base ``types.test``, not ``types``).
        stem = candidate.name[: -len(candidate.suffix)]
        swapped_base = candidate.parent / stem
        for source_suffix in source_suffixes:
            swapped = candidate.parent / f"{stem}{source_suffix}"
            if swapped in path_to_node:
                return path_to_node[swapped]
        for source_suffix in source_suffixes:
            indexed = swapped_base / f"index{source_suffix}"
            if indexed in path_to_node:
                return path_to_node[indexed]
    return None


def _test_convention_key(test_path: Path, project_root: Path) -> str | None:
    relative_parts = _relative_id(test_path, project_root).split("/")
    name = test_path.name

    for marker in (".test.", ".spec.", ".e2e."):
        if marker in name:
            return name.split(marker, 1)[0]

    if test_path.suffix == ".py" and any(part in {"tests", "test"} for part in relative_parts[:-1]):
        stem = test_path.stem
        if stem.startswith("test_"):
            return stem.removeprefix("test_")
        if stem.endswith("_test"):
            return stem.removesuffix("_test")

    return None


def _match_impl_by_convention(convention_key: str, path_to_node: dict[Path, str]) -> set[str]:
    matches: set[str] = set()
    for _impl_path, node_id in path_to_node.items():
        if convention_key in _impl_convention_tokens(node_id):
            matches.add(node_id)
    return matches


def _impl_convention_tokens(node_id: str) -> set[str]:
    path = Path(node_id)
    parts = [*path.with_suffix("").parts]
    tokens = {path.stem}
    if len(parts) >= 2:
        tokens.add("_".join(parts[-2:]))
    if len(parts) >= 3:
        tokens.add("_".join(parts[-3:]))
    return tokens


def _convention_path_candidates(test_path: Path, project_root: Path, convention_key: str) -> list[Path]:
    candidates: list[Path] = []
    suffix_groups = {
        ".py": [".py"],
        ".rs": [".rs"],
        ".rb": [".rb"],
        ".cs": [".cs"],
        ".kt": [".kt", ".kts"],
        ".swift": [".swift"],
        ".exs": [".ex", ".exs"],
        ".scala": [".scala"],
        ".cpp": [".cpp", ".c", ".h", ".hpp"],
    }
    suffixes = suffix_groups.get(test_path.suffix, [".ts", ".tsx", ".js", ".jsx"])

    if any(marker in test_path.name for marker in (".test.", ".spec.", ".e2e.")):
        candidates.append((test_path.parent / convention_key).resolve())

    for root_name in ("codd", "src"):
        for suffix in suffixes:
            candidates.append((project_root / root_name / f"{convention_key}{suffix}").resolve())

    return candidates


_TEST_DIR_NAMES = {"tests", "test", "spec", "__tests__"}


def _is_test_file(file_path: Path, project_root: Path) -> bool:
    relative_parts = _relative_id(file_path, project_root).split("/")
    name = file_path.name
    # ``.e2e.`` is a legitimate e2e naming convention (vitest/jest/Angular)
    # alongside ``.test.``/``.spec.``; recognising it keeps a generated
    # ``foo.e2e.ts`` e2e classified as a TEST node in the DAG.
    if any(marker in name for marker in (".test.", ".spec.", ".e2e.")):
        return True
    if file_path.suffix == ".bats":
        return True
    in_test_dir = any(part in _TEST_DIR_NAMES for part in relative_parts[:-1])
    if file_path.suffix == ".py":
        # Python keeps the stricter pytest/unittest convention even under a test
        # directory (``test_*.py`` / ``*_test.py``) to avoid pulling fixtures.
        if in_test_dir:
            return name.startswith("test_") or name.endswith("_test.py")
        return False
    # Other languages: a source file living under a conventional test directory
    # is a test even without a ``.test.`` infix — e.g. Mocha/Tape ``test/app.js``
    # (Express) or ``spec/foo.js``. The caller already gates on ``test_suffixes``
    # and the configured ``test_file_patterns`` (scoped to the project's test
    # dirs), so this never sweeps in arbitrary source files.
    return in_test_dir


def _load_import_aliases(project_root: Path, settings: dict[str, Any]) -> dict[str, list[str]]:
    aliases: dict[str, list[str]] = {}
    configured = settings.get("import_aliases", {})
    if isinstance(configured, dict):
        for pattern, targets in configured.items():
            values = targets if isinstance(targets, list) else [targets]
            aliases[str(pattern)] = [str(value) for value in values]

    tsconfig = project_root / "tsconfig.json"
    if tsconfig.is_file():
        try:
            payload = json.loads(tsconfig.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
        paths = payload.get("compilerOptions", {}).get("paths", {})
        if isinstance(paths, dict):
            for pattern, targets in paths.items():
                if isinstance(targets, list):
                    aliases.setdefault(str(pattern), []).extend(str(target) for target in targets)
    return aliases


def _alias_candidates(import_ref: str, project_root: Path, aliases: dict[str, list[str]]) -> list[Path]:
    candidates: list[Path] = []
    for pattern, targets in aliases.items():
        if "*" in pattern:
            prefix, suffix = pattern.split("*", 1)
            if not import_ref.startswith(prefix) or (suffix and not import_ref.endswith(suffix)):
                continue
            wildcard = import_ref[len(prefix) : len(import_ref) - len(suffix) if suffix else len(import_ref)]
            for target in targets:
                candidates.append((project_root / target.replace("*", wildcard)).resolve())
        elif import_ref == pattern:
            for target in targets:
                candidates.append((project_root / target).resolve())
    return candidates


def _glob_project_paths(
    project_root: Path,
    patterns: Any,
    exclude_patterns: Any = None,
) -> list[Path]:
    project_root_resolved = project_root.resolve()
    paths: dict[str, Path] = {}
    for pattern in _as_list(patterns):
        if not isinstance(pattern, str) or not pattern:
            continue
        for expanded in _expand_braces(pattern):
            # Root-jail via the shared path_safety closure: a pattern such as
            # ``../outside/*.py`` (or an in-root symlink whose target escapes the
            # tree) can glob files outside the project. ``iter_project_glob``
            # resolves each match (following symlinks) and keeps only in-root
            # ones, so an out-of-root file never becomes a DAG node (which would
            # otherwise let it satisfy coverage → false-green). In-root paths are
            # unaffected.
            for resolved in iter_project_glob(project_root, expanded):
                paths[str(resolved)] = resolved
    excludes = [
        str(pattern)
        for pattern in _as_list(exclude_patterns)
        if isinstance(pattern, str) and pattern.strip()
    ]
    if not excludes:
        return [paths[key] for key in sorted(paths)]
    filtered: list[Path] = []
    for key in sorted(paths):
        path = paths[key]
        if _path_matches_any_pattern(path, project_root_resolved, excludes):
            continue
        filtered.append(path)
    return filtered


def _path_matches_any_pattern(
    path: Path,
    project_root: Path,
    patterns: list[str],
) -> bool:
    try:
        relative = path.resolve().relative_to(project_root)
    except ValueError:
        return False
    rel_text = relative.as_posix()

    for pattern in patterns:
        if _glob_pattern_to_regex(pattern).match(rel_text):
            return True
    return False


_GLOB_REGEX_CACHE: dict[str, "re.Pattern[str]"] = {}


def _glob_pattern_to_regex(pattern: str) -> "re.Pattern[str]":
    """Translate a glob pattern (with ``**`` recursion) into a regex.

    Recognised tokens:

    * ``**/`` — zero or more path segments (greedy across separators).
    * ``**`` — anything (including ``/``); used at end of a pattern.
    * ``*`` — any chars except ``/``.
    * ``?`` — single char except ``/``.
    * Anything else — literal.

    Patterns such as ``**/dist/**`` match a path containing ``dist`` at any
    depth, ``src/lib/**/*.ts`` matches both ``src/lib/x.ts`` and
    ``src/lib/sub/x.ts``.
    """

    cached = _GLOB_REGEX_CACHE.get(pattern)
    if cached is not None:
        return cached

    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 3] == "**/":
            parts.append("(?:[^/]+/)*")
            i += 3
        elif pattern[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    compiled = re.compile("^" + "".join(parts) + "$")
    _GLOB_REGEX_CACHE[pattern] = compiled
    return compiled


def _expand_braces(pattern: str) -> list[str]:
    match = re.search(r"\{([^{}]+)\}", pattern)
    if not match:
        return [pattern]
    expanded: list[str] = []
    for value in match.group(1).split(","):
        expanded.extend(_expand_braces(pattern[: match.start()] + value + pattern[match.end() :]))
    return expanded


def _read_default_settings(project_type: str) -> dict[str, Any]:
    path = DEFAULTS_DIR / f"{project_type}.yaml"
    if not path.is_file():
        path = DEFAULTS_DIR / f"{DEFAULT_PROJECT_TYPE}.yaml"
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return payload if isinstance(payload, dict) else {}


def _detect_project_type(project_root: Path) -> str:
    root = Path(project_root)
    if (root / "Cargo.toml").is_file():
        return "rust"
    if (root / "Gemfile").is_file():
        return "ruby"
    if (root / "package.json").is_file():
        return "web"
    if (root / "go.mod").is_file():
        return "go"
    if any(root.glob("*.csproj")) or any(root.glob("*.sln")):
        return "csharp"
    if (root / "CMakeLists.txt").is_file() or (
        (root / "Makefile").is_file() and _has_any_file(root, ("*.c", "*.cpp"))
    ):
        return "cpp_embedded"
    if any(root.glob("*.gradle.kts")):
        return "kotlin"
    if (root / "pom.xml").is_file():
        return "java"
    if (root / "build.gradle").is_file() or any(root.glob("*.gradle")):
        if _has_any_file(root, ("*.kt", "*.kts")):
            return "kotlin"
        return "java"
    if (root / "mix.exs").is_file():
        return "elixir"
    if (root / "build.sbt").is_file():
        return "scala"
    if _has_any_file(root, ("*.swift",)):
        return "swift"
    return "generic"


def _has_any_file(project_root: Path, patterns: tuple[str, ...]) -> bool:
    for pattern in patterns:
        if any(path.is_file() for path in project_root.rglob(pattern)):
            return True
    return False


def _load_suffix_config(project_root: Path, codd_yaml: dict[str, Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    implementation_suffixes = _suffixes_from_config(codd_yaml, "implementation_suffixes")
    test_suffixes = _suffixes_from_config(codd_yaml, "test_suffixes")
    project_type = _project_type(codd_yaml) or _detect_project_type(project_root)
    defaults = _read_suffix_default_mapping(project_type)

    if implementation_suffixes is None:
        implementation_suffixes = _suffixes_from_config(defaults, "implementation_suffixes")
        if implementation_suffixes is None:
            LOGGER.warning(
                "DAG suffix defaults for project_type=%s missing implementation_suffixes; using legacy fallback",
                project_type,
            )
            implementation_suffixes = LEGACY_IMPLEMENTATION_SUFFIXES
    if test_suffixes is None:
        test_suffixes = _suffixes_from_config(defaults, "test_suffixes")
        if test_suffixes is None:
            LOGGER.warning(
                "DAG suffix defaults for project_type=%s missing test_suffixes; using legacy fallback",
                project_type,
            )
            test_suffixes = LEGACY_TEST_SUFFIXES

    implementation_suffixes = _extend_suffixes(
        implementation_suffixes,
        _suffixes_from_config(codd_yaml, "implementation_suffixes_extend"),
    )
    test_suffixes = _extend_suffixes(
        test_suffixes,
        _suffixes_from_config(codd_yaml, "test_suffixes_extend"),
    )
    return implementation_suffixes, test_suffixes


def _read_suffix_default_mapping(project_type: str) -> dict[str, Any]:
    for suffix_type in (project_type, DEFAULT_PROJECT_TYPE):
        path = DEFAULTS_DIR / f"{suffix_type}.yaml"
        if not path.is_file():
            continue
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            LOGGER.warning("Could not load DAG suffix defaults from %s: %s", path, exc)
            return {}
        if isinstance(payload, dict):
            return payload
        LOGGER.warning("DAG suffix defaults %s must contain a YAML mapping; using legacy fallback", path)
        return {}
    LOGGER.warning("DAG suffix defaults for project_type=%s not found; using legacy fallback", project_type)
    return {}


def _suffixes_from_config(config: dict[str, Any], key: str) -> tuple[str, ...] | None:
    value = config.get(key)
    if value is None and isinstance(config.get("dag"), dict):
        value = config["dag"].get(key)
    return _suffix_tuple(value)


def _suffix_tuple(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    suffixes: list[str] = []
    for item in _as_list(value):
        if not isinstance(item, str) or not item.strip():
            continue
        suffix = item.strip()
        if not suffix.startswith("."):
            suffix = f".{suffix}"
        if suffix not in suffixes:
            suffixes.append(suffix)
    return tuple(suffixes) if suffixes else None


def _extend_suffixes(base: tuple[str, ...], extensions: tuple[str, ...] | None) -> tuple[str, ...]:
    suffixes = list(base)
    for suffix in extensions or ():
        if suffix not in suffixes:
            suffixes.append(suffix)
    return tuple(suffixes)


def _dag_overrides(config: dict[str, Any]) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    dag_section = config.get("dag", {})
    if isinstance(dag_section, dict):
        overrides = _deep_merge(overrides, _normalize_dag_section(dag_section))

    direct_keys = {
        "design_doc_patterns",
        "impl_file_patterns",
        "test_file_patterns",
        "implementation_suffixes",
        "implementation_suffixes_extend",
        "test_suffixes",
        "test_suffixes_extend",
        "plan_task_file",
        "lexicon_file",
        "import_aliases",
        "design_doc_extraction",
    }
    for key in direct_keys:
        if key in config:
            overrides[key] = deepcopy(config[key])
    return overrides


def _coherence_settings(*configs: dict[str, Any]) -> dict[str, Any]:
    coherence: dict[str, Any] = {"capability_patterns": {}}
    for config in configs:
        section = config.get("coherence", {})
        if isinstance(section, dict):
            coherence = _deep_merge(coherence, section)
    if not isinstance(coherence.get("capability_patterns"), dict):
        coherence["capability_patterns"] = {}
    return coherence


def _extraction_settings(*configs: dict[str, Any]) -> dict[str, Any]:
    extraction: dict[str, Any] = {"frontmatter_alias": {}}
    for config in configs:
        section = config.get("extraction", {})
        if isinstance(section, dict):
            extraction = _deep_merge(extraction, section)
    if not isinstance(extraction.get("frontmatter_alias"), dict):
        extraction["frontmatter_alias"] = {}
    return extraction


def _frontmatter_alias_settings(settings: dict[str, Any]) -> dict[str, str]:
    extraction = settings.get("extraction", {})
    if not isinstance(extraction, dict):
        return {}
    aliases = extraction.get("frontmatter_alias", {})
    if not isinstance(aliases, dict):
        return {}
    return {
        str(alias_key).strip(): str(canonical_key).strip()
        for alias_key, canonical_key in aliases.items()
        if str(alias_key).strip() and str(canonical_key).strip()
    }


def _capability_patterns(settings: dict[str, Any]) -> dict[str, Any]:
    coherence = settings.get("coherence", {})
    if not isinstance(coherence, dict):
        return {}
    patterns = coherence.get("capability_patterns", {})
    return patterns if isinstance(patterns, dict) else {}


def _apply_common_node_patterns(settings: dict[str, Any], config: dict[str, Any]) -> None:
    """Capture ``common_node_patterns`` from project / requested config.

    Recognises both ``common_node_patterns:`` at the top level (preferred,
    sibling of ``scan:``) and ``scan.common_node_patterns:`` (nested under
    scan for users who prefer to colocate scan-related knobs). Both feed
    the same ``settings['common_node_patterns']`` list.
    """

    if not isinstance(config, dict):
        return
    patterns: list[str] = []
    top = config.get("common_node_patterns")
    if isinstance(top, list):
        patterns.extend(
            str(item) for item in top if isinstance(item, str) and item.strip()
        )
    scan = config.get("scan")
    if isinstance(scan, dict):
        nested = scan.get("common_node_patterns")
        if isinstance(nested, list):
            patterns.extend(
                str(item) for item in nested if isinstance(item, str) and item.strip()
            )
    if patterns:
        _extend_unique(settings, "common_node_patterns", patterns)


def _design_doc_declares_common(
    frontmatter: Any, attributes: Any
) -> bool:
    """Return True when a design doc opts into ``kind="common"`` via frontmatter.

    Recognised keys (any one wins):
    * ``codd.node_type`` (preferred, lives under the ``codd:`` block)
    * top-level ``node_type`` (legacy / convenience)
    """

    for source in (frontmatter, attributes):
        if not isinstance(source, dict):
            continue
        node_type = source.get("node_type")
        if isinstance(node_type, str) and node_type.strip().lower() == "common":
            return True
        codd_block = source.get("codd")
        if isinstance(codd_block, dict):
            value = codd_block.get("node_type")
            if isinstance(value, str) and value.strip().lower() == "common":
                return True
    return False


def _common_node_patterns(settings: dict[str, Any]) -> list[str]:
    """Return glob patterns that should be classified as ``kind='common'``.

    Common nodes represent shared infrastructure (DB clients, middleware,
    framework config, generated artifacts) that exist outside any single
    design document's scope. They participate in the DAG so that change
    impact can be traced, but they are exempt from C5 transitive_closure
    unreachable_nodes since requiring every common file to have a parent
    design_doc would force the entire codebase to be re-modelled as a tree.
    """

    raw = settings.get("common_node_patterns")
    if not isinstance(raw, list):
        return []
    expanded: list[str] = []
    for pattern in raw:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        expanded.extend(_expand_braces(pattern.strip()))
    return expanded


def _runtime_evidence_for_file(file_path: Path, node_id: str, capability_patterns: dict[str, Any]) -> list[dict]:
    evidence = scan_capability_evidence(file_path, capability_patterns)
    absolute_prefix = f"{file_path.as_posix()}:"
    relative_prefix = f"{node_id}:"
    for item in evidence:
        line_ref = item.get("line_ref")
        if isinstance(line_ref, str) and line_ref.startswith(absolute_prefix):
            item["line_ref"] = relative_prefix + line_ref.removeprefix(absolute_prefix)
    return evidence


def _apply_scan_patterns(settings: dict[str, Any], config: dict[str, Any]) -> None:
    scan = config.get("scan", {})
    if not isinstance(scan, dict):
        return

    source_dirs = _as_list(scan.get("source_dirs"))
    test_dirs = _as_list(scan.get("test_dirs"))
    doc_dirs = _as_list(scan.get("doc_dirs"))
    # Shared safe accessor (codd.discovery); the settings key name
    # ("scan_exclude_patterns") and the DAG glob engine are unchanged.
    exclude_patterns = shared_scan_exclude_patterns(config)

    if source_dirs:
        _extend_unique(
            settings,
            "impl_file_patterns",
            _file_patterns_for_dirs(
                source_dirs,
                _suffix_tuple(settings.get("implementation_suffixes")) or LEGACY_IMPLEMENTATION_SUFFIXES,
            ),
        )
    if test_dirs:
        _extend_unique(
            settings,
            "test_file_patterns",
            _file_patterns_for_dirs(test_dirs, _suffix_tuple(settings.get("test_suffixes")) or LEGACY_TEST_SUFFIXES),
        )
    if doc_dirs:
        _extend_unique(settings, "design_doc_patterns", _file_patterns_for_dirs(doc_dirs, (".md",)))
    if exclude_patterns:
        _extend_unique(settings, "scan_exclude_patterns", exclude_patterns)


def _normalize_dag_section(section: dict[str, Any]) -> dict[str, Any]:
    normalized = deepcopy(section)
    node_extraction = normalized.pop("node_extraction", None)
    if isinstance(node_extraction, dict):
        if "design_glob" in node_extraction:
            normalized["design_doc_patterns"] = node_extraction["design_glob"]
        if "impl_glob" in node_extraction:
            normalized["impl_file_patterns"] = node_extraction["impl_glob"]
        if "test_glob" in node_extraction:
            normalized["test_file_patterns"] = node_extraction["test_glob"]
        if "plan_path" in node_extraction:
            normalized["plan_task_file"] = node_extraction["plan_path"]
    return normalized


def _project_type(config: dict[str, Any]) -> str | None:
    value = config.get("project_type")
    if isinstance(value, str) and value:
        return value
    project = config.get("project", {})
    if isinstance(project, dict):
        value = project.get("type") or project.get("project_type")
        if isinstance(value, str) and value:
            return value
    return None


def _deep_merge(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(defaults)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _file_patterns_for_dirs(dirs: list[Any], suffixes: tuple[str, ...]) -> list[str]:
    patterns: list[str] = []
    for directory in dirs:
        if not isinstance(directory, str) or not directory.strip():
            continue
        stripped = directory.strip()
        # Preserve an absolute in-root dir (e.g. ``/home/tono/proj/src``) as
        # absolute so the shared glob jail (``iter_project_glob``) can rebase it
        # to project-relative and match its files. Blindly stripping the leading
        # slash rebased it onto a wrong relative path → no match → false-RED.
        # Out-of-root absolute dirs are rejected downstream by the jail.
        if Path(stripped).is_absolute():
            base = stripped.rstrip("/")
        else:
            base = stripped.strip("/")
            if not base or base == ".":
                base = "**"
        for suffix in suffixes:
            patterns.append(f"{base}/**/*{suffix}")
    return patterns


def _extend_unique(settings: dict[str, Any], key: str, values: list[str]) -> None:
    current = [str(item) for item in _as_list(settings.get(key)) if item]
    for value in values:
        if value not in current:
            current.append(value)
    settings[key] = current


def _add_node_once(dag: DAG, node: Node) -> None:
    if node.id not in dag.nodes:
        dag.add_node(node)


def _relative_id(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return path.as_posix()


def _project_path(project_root: Path, path_text: str) -> Path:
    path = Path(path_text).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (project_root / path).resolve()


def _jailed_project_path(project_root: Path, path_text: str) -> Path | None:
    """Resolve a config path, returning ``None`` when it escapes the project root.

    Use at *read* sites (the path is handed to ``read_text``): an absolute config
    path pointing outside the project must not leak file contents. ID-resolution
    sites keep using :func:`_project_path` directly — they only compute a relative
    id and fail to match, never read.

    Delegates to the shared :func:`codd.path_safety.resolve_project_path` jail so
    every config-path read site rejects/accepts the same raw path identically.
    """
    return resolve_project_path(project_root, path_text)


def _normalize_output_path(path_text: str) -> str:
    return Path(path_text).as_posix().lstrip("./")


def _language_for_path(path: Path) -> str:
    return {
        ".py": "python",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".js": "javascript",
        ".jsx": "javascript",
        ".go": "go",
        ".java": "java",
        ".rs": "rust",
        ".rb": "ruby",
        ".cs": "csharp",
        ".c": "c",
        ".cpp": "cpp",
        ".cc": "cpp",
        ".cxx": "cpp",
        ".h": "cpp",
        ".hpp": "cpp",
        ".hh": "cpp",
        ".kt": "kotlin",
        ".kts": "kotlin",
        ".swift": "swift",
        ".ex": "elixir",
        ".exs": "elixir",
        ".scala": "scala",
    }.get(path.suffix, "unknown")


def _looks_like_project_path(value: str) -> bool:
    generic_suffixes, _ = _load_suffix_config(Path.cwd(), {"project_type": DEFAULT_PROJECT_TYPE})
    return "/" in value and Path(value).suffix in generic_suffixes


def _mermaid_id(node_id: str) -> str:
    return "n_" + re.sub(r"[^A-Za-z0-9_]", "_", node_id)


def _escape_mermaid(value: str) -> str:
    return value.replace('"', '\\"')
