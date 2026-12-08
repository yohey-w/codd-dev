"""Thin extraction adapters used by the DAG builder."""

from __future__ import annotations

import re
import warnings
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml

from codd.design_consistency import strip_behavior_anchors
from codd.frontmatter import apply_aliases, as_list as _as_list, parse_frontmatter, with_design_operation_flow
from codd.path_safety import resolve_project_path
from codd.requirements_meta import normalize_operation_flow


_IMPORT_SPECIFIER_RE = re.compile(
    r"""
    (?:
        import\s+(?:type\s+)?(?:[^'"]*?\s+from\s*)?
      | export\s+(?:type\s+)?[^'"]*?\s+from\s*
      | require\(\s*
      | import\(\s*
    )
    ['"]([^'"]+)['"]
    """,
    re.VERBOSE,
)

RUNTIME_CONSTRAINT_REQUIRED_FIELDS = ("capability", "required", "rationale")
USER_JOURNEY_REQUIRED_FIELDS = ("name", "criticality", "steps", "required_capabilities", "expected_outcome_refs")
USER_JOURNEY_LIST_FIELDS = ("steps", "required_capabilities", "expected_outcome_refs")
DISPLAY_FIELD_REQUIRED_FIELDS = ("field_id",)
DISPLAY_FIELD_LIST_FIELDS = ("lexicon_refs", "evidence_signals")
PRESENTATION_SPEC_REQUIRED_FIELDS = ("field_id",)
PRESENTATION_SPEC_LIST_FIELDS = ("lexicon_refs", "evidence_signals", "expected_presentation_signals")
AGGREGATION_POLICY_REQUIRED_FIELDS = ("field_id",)
AGGREGATION_POLICY_LIST_FIELDS = ("evidence_signals", "expected_aggregation_signals", "allowed_policies")
# Resource-flow contracts: a capability that CONSUMES a contract resource needs an
# obligation that PRODUCES it (the data-field sibling of the enablement axis).
RESOURCE_CONTRACT_REQUIRED_FIELDS = ("resource",)
RESOURCE_CONTRACT_LIST_FIELDS = ("aliases", "consumers", "producers", "externally_provided_by")
CAPABILITY_CONTRACT_REQUIRED_FIELDS = ("capability",)
CAPABILITY_CONTRACT_LIST_FIELDS = ("consumes", "produces", "requires", "required_by_journeys")
DESIGN_DOC_ATTRIBUTE_SCHEMAS = {
    "runtime_constraints": {
        "required_fields": RUNTIME_CONSTRAINT_REQUIRED_FIELDS,
        "list_fields": (),
    },
    "user_journeys": {
        "required_fields": USER_JOURNEY_REQUIRED_FIELDS,
        "list_fields": USER_JOURNEY_LIST_FIELDS,
    },
    "coverage_axes": {
        "required_fields": (),
        "list_fields": (),
    },
    "display_fields": {
        "required_fields": DISPLAY_FIELD_REQUIRED_FIELDS,
        "list_fields": DISPLAY_FIELD_LIST_FIELDS,
    },
    "presentation_specs": {
        "required_fields": PRESENTATION_SPEC_REQUIRED_FIELDS,
        "list_fields": PRESENTATION_SPEC_LIST_FIELDS,
    },
    "aggregation_policies": {
        "required_fields": AGGREGATION_POLICY_REQUIRED_FIELDS,
        "list_fields": AGGREGATION_POLICY_LIST_FIELDS,
    },
    "resource_contracts": {
        "required_fields": RESOURCE_CONTRACT_REQUIRED_FIELDS,
        "list_fields": RESOURCE_CONTRACT_LIST_FIELDS,
    },
    "capability_contracts": {
        "required_fields": CAPABILITY_CONTRACT_REQUIRED_FIELDS,
        "list_fields": CAPABILITY_CONTRACT_LIST_FIELDS,
    },
}
DESIGN_DOC_ATTRIBUTE_KEYS = tuple(DESIGN_DOC_ATTRIBUTE_SCHEMAS)
LANGUAGE_SUFFIXES = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".java": "java",
}


def _confine_or_none(path: Path, project_root: Path | str | None) -> Path | None:
    """Confine ``path`` to ``project_root`` for sink-level defense-in-depth.

    Pure path logic via the shared :func:`codd.path_safety.resolve_project_path`
    closure (resolve → follow symlinks → root containment). Returns the resolved
    in-root path, ``None`` when it escapes the root, or — when ``project_root``
    is ``None`` — the path unchanged (legacy: no jail, no resolution).
    """

    if project_root is None:
        return Path(path)
    return resolve_project_path(project_root, path)


def extract_imports(file_path: Path, *, project_root: Path | str | None = None) -> list[str]:
    """Return import specifiers from a source file.

    The existing source extractor classifies imports for scan output. The DAG
    builder needs raw specifiers so it can resolve them against the final node
    set, including aliases from project configuration.

    ``file_path`` is a user-path-controllable source path. When ``project_root``
    is supplied it is resolved+confined via the shared path_safety closure
    before the read (sink-level defense-in-depth); an escaping path reads no
    evidence and returns ``[]`` (fail-closed). Omitting ``project_root``
    preserves the legacy behavior.
    """

    read_target = _confine_or_none(file_path, project_root)
    if read_target is None:
        return []
    content = read_target.read_text(encoding="utf-8", errors="ignore")
    return [match.group(1) for match in _IMPORT_SPECIFIER_RE.finditer(content)]


def scan_capability_evidence(
    impl_file_path: Path,
    capability_patterns: dict,
    *,
    project_root: Path | str | None = None,
) -> list[dict]:
    """Scan an implementation file using project-declared capability patterns.

    ``impl_file_path`` is a user-path-controllable impl path. When
    ``project_root`` is supplied it is resolved+confined via the shared
    path_safety closure before the read (sink-level defense-in-depth); an
    escaping path yields no evidence and returns ``[]`` (fail-closed). Omitting
    ``project_root`` preserves the legacy behavior.
    """

    if not isinstance(capability_patterns, dict) or not capability_patterns:
        return []

    read_target = _confine_or_none(impl_file_path, project_root)
    if read_target is None:
        return []

    matchers = _capability_matchers(capability_patterns, read_target)
    if not matchers:
        return []

    evidence: list[dict] = []
    content = read_target.read_text(encoding="utf-8", errors="ignore")
    display_path = read_target.as_posix()
    for line_number, line in enumerate(content.splitlines(), start=1):
        for capability_kind, regex, value in matchers:
            if regex.search(line):
                evidence.append(
                    {
                        "capability_kind": capability_kind,
                        "value": value,
                        "line_ref": f"{display_path}:{line_number}",
                        "source": "capability_patterns",
                    }
                )
    return evidence


def extract_design_doc_metadata(
    md_path: Path,
    *,
    frontmatter_alias: dict[str, str] | None = None,
    project_root: Path | str | None = None,
) -> dict[str, Any]:
    """Return Markdown frontmatter and normalized ``depends_on`` entries.

    ``md_path`` is a user-path-controllable design-doc path. When
    ``project_root`` is supplied it is resolved+confined via the shared
    path_safety closure before the read (sink-level defense-in-depth). An
    escaping path is fail-closed by *raising* ``ValueError`` — consistent with
    this function's existing contract of failing loudly on malformed frontmatter
    (DAG construction must never silently consume / drop an out-of-root doc).
    Omitting ``project_root`` preserves the legacy behavior.
    """

    if project_root is not None:
        confined = resolve_project_path(project_root, md_path)
        if confined is None:
            raise ValueError(f"design doc path escapes project root: {md_path}")
        md_path = confined
    content = md_path.read_text(encoding="utf-8", errors="ignore")
    parsed = parse_frontmatter(content)
    if parsed.exception is not None:
        # DAG construction must fail loudly on malformed frontmatter: a doc
        # whose node_id cannot be read would otherwise silently drop a node.
        raise parsed.exception
    frontmatter: dict[str, Any] = parsed.mapping
    body = strip_behavior_anchors(parsed.body)

    frontmatter = resolve_frontmatter_aliases(frontmatter, frontmatter_alias)
    frontmatter = with_design_operation_flow(parsed, frontmatter)
    codd_meta = frontmatter.get("codd", {})
    if not isinstance(codd_meta, dict):
        codd_meta = {}

    depends_on = _as_list(
        frontmatter.get("depends_on", codd_meta.get("depends_on", frontmatter.get("dependencies", [])))
    )

    attributes = extract_design_doc_journey_attrs(frontmatter)
    operation_flow = normalize_operation_flow(
        frontmatter.get("operation_flow", codd_meta.get("operation_flow")),
        source=f"{md_path}.operation_flow",
    )
    if operation_flow is not None:
        attributes["operation_flow"] = operation_flow
    expected_extraction = codd_meta.get("expected_extraction", frontmatter.get("expected_extraction"))
    if isinstance(expected_extraction, dict):
        attributes["expected_extraction"] = deepcopy(expected_extraction)

    return {
        "frontmatter": frontmatter,
        "depends_on": depends_on,
        "node_id": codd_meta.get("node_id") or frontmatter.get("node_id"),
        "attributes": attributes,
        "body": body,
    }


def extract_verification_means_catalog(
    project_lexicon_path: Path,
    *,
    project_root: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return a project lexicon catalog override for LLM prompt resolution.

    ``project_lexicon_path`` is a user-path-controllable lexicon path. When
    ``project_root`` is supplied it is resolved+confined via the shared
    path_safety closure before the read (sink-level defense-in-depth); an
    escaping path is fail-closed and returns ``None`` (already the sentinel for
    "no catalog available"). Omitting ``project_root`` preserves the legacy
    behavior.
    """

    read_target = _confine_or_none(project_lexicon_path, project_root)
    if read_target is None or not read_target.is_file():
        return None
    payload = yaml.safe_load(read_target.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        return None
    catalog = payload.get("verification_means_catalog")
    return deepcopy(catalog) if isinstance(catalog, dict) else None


def resolve_frontmatter_aliases(
    frontmatter: dict[str, Any],
    frontmatter_alias: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return frontmatter with configured alias keys copied to canonical keys."""

    return apply_aliases(frontmatter, frontmatter_alias)


def extract_design_doc_journey_attrs(
    frontmatter: dict[str, Any],
    *,
    strict: bool = False,
    frontmatter_alias: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Extract declarative journey attributes from design-doc frontmatter.

    Invalid entries emit warnings by default so existing design documents stay
    buildable while authors get actionable feedback.
    """

    resolved = resolve_frontmatter_aliases(frontmatter, frontmatter_alias)
    attributes: dict[str, Any] = {key: [] for key in DESIGN_DOC_ATTRIBUTE_KEYS}
    for key, schema in DESIGN_DOC_ATTRIBUTE_SCHEMAS.items():
        if key not in resolved:
            continue
        attributes[key] = _extract_structured_entries(
            resolved,
            key=key,
            required_fields=tuple(schema["required_fields"]),
            list_fields=tuple(schema["list_fields"]),
            strict=strict,
        )
    return attributes


def _extract_structured_entries(
    frontmatter: dict[str, Any],
    *,
    key: str,
    required_fields: tuple[str, ...],
    list_fields: tuple[str, ...],
    strict: bool,
) -> list[dict[str, Any]]:
    value = frontmatter.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list):
        _warn_or_raise(f"design_doc.{key} must be a list; ignoring {type(value).__name__}", strict=strict)
        return []

    entries: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            _warn_or_raise(f"design_doc.{key}[{index}] must be a mapping; ignoring entry", strict=strict)
            continue

        entry = deepcopy(item)
        missing = [field for field in required_fields if field not in entry]
        if missing:
            _warn_or_raise(
                f"design_doc.{key}[{index}] missing required field(s): {', '.join(missing)}",
                strict=strict,
            )

        for field in list_fields:
            if field not in entry or entry[field] is None:
                entry[field] = []
                continue
            if not isinstance(entry[field], list):
                _warn_or_raise(
                    f"design_doc.{key}[{index}].{field} should be a list; coercing value",
                    strict=strict,
                )
                entry[field] = _as_list(entry[field])

        entries.append(entry)
    return entries


def _warn_or_raise(message: str, *, strict: bool) -> None:
    if strict:
        raise ValueError(message)
    warnings.warn(message, UserWarning, stacklevel=3)


def _capability_matchers(capability_patterns: dict, impl_file_path: Path) -> list[tuple[str, re.Pattern[str], Any]]:
    matchers: list[tuple[str, re.Pattern[str], Any]] = []
    file_language = _language_for_path(impl_file_path)
    for capability_kind, pattern_spec in capability_patterns.items():
        for match_spec in _pattern_match_specs(pattern_spec):
            if not _match_spec_applies_to_language(match_spec, file_language, impl_file_path.suffix):
                continue
            regex_text = match_spec.get("regex")
            if not isinstance(regex_text, str) or not regex_text:
                continue
            try:
                regex = re.compile(regex_text)
            except re.error:
                continue
            value = match_spec.get("value", pattern_spec.get("value", True) if isinstance(pattern_spec, dict) else True)
            matchers.append((str(capability_kind), regex, value))
    return matchers


def _pattern_match_specs(pattern_spec: Any) -> list[dict[str, Any]]:
    if isinstance(pattern_spec, dict):
        matches = pattern_spec.get("matches")
        if isinstance(matches, list):
            return [match for match in matches if isinstance(match, dict)]
        if "regex" in pattern_spec:
            return [pattern_spec]
    if isinstance(pattern_spec, list):
        return [match for match in pattern_spec if isinstance(match, dict)]
    return []


def _match_spec_applies_to_language(match_spec: dict[str, Any], file_language: str, suffix: str) -> bool:
    languages = match_spec.get("languages")
    if not languages:
        return True
    values = languages if isinstance(languages, list) else [languages]
    normalized = {_normalize_language(value) for value in values}
    return file_language in normalized or suffix.lstrip(".").lower() in normalized


def _normalize_language(value: Any) -> str:
    text = str(value).lower().strip().lstrip(".")
    return {
        "py": "python",
        "ts": "typescript",
        "tsx": "typescript",
        "js": "javascript",
        "jsx": "javascript",
    }.get(text, text)


def _language_for_path(path: Path) -> str:
    return LANGUAGE_SUFFIXES.get(path.suffix, "unknown")
