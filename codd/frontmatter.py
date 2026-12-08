"""Single source of truth for YAML frontmatter parsing.

YAML frontmatter is the authoritative carrier of CoDD metadata
(``codd.node_id``, ``depends_on``, conventions, restoration provenance).
Historically seven near-duplicate parsers diverged on nested-``codd:``
handling, error behavior, body splitting, and list coercion. Every reader
of ``---``-delimited frontmatter must go through this module.

Semantics
---------
* A frontmatter block is an opening line whose stripped content is ``---``
  (a UTF-8 BOM before it is tolerated) followed by a closing line whose
  stripped content is ``---``. The YAML between the delimiters must load
  to a mapping (an empty block loads to ``{}``).
* Lenient mode (default) never raises: absence, an unclosed block, or
  invalid YAML yield an empty mapping; ``strict=True`` raises
  :class:`FrontmatterError` with a machine-readable ``code``.
* The body returned by :func:`split_frontmatter` preserves the original
  text bytes after the closing delimiter line (no re-joining of lines).
"""

from __future__ import annotations

import warnings
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from re import Match
from typing import Any, Mapping

import yaml

__all__ = [
    "FrontmatterError",
    "ParsedFrontmatter",
    "apply_aliases",
    "as_list",
    "codd_block",
    "frontmatter_or_yaml_payload",
    "parse_frontmatter",
    "read_frontmatter",
    "split_frontmatter",
]

_BOM = "\ufeff"
_DELIMITER = "---"
RESTORATION_METADATA_KEYS = ("provenance", "confidence_bands", "open_questions", "assumptions")

#: Error codes carried by :class:`FrontmatterError` / :class:`ParsedFrontmatter`.
ERROR_UNCLOSED = "unclosed"
ERROR_INVALID_YAML = "invalid_yaml"
ERROR_NOT_MAPPING = "not_mapping"
ERROR_READ = "read_error"


class FrontmatterError(ValueError):
    """Raised in strict mode when a frontmatter block is malformed."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ParsedFrontmatter:
    """Rich parse result for call sites that need exact legacy semantics.

    ``body`` is the text after the closing delimiter line when a complete
    block was found (even if its YAML was invalid or not a mapping); when no
    complete block exists, ``body`` is the original text.
    """

    mapping: dict[str, Any]
    body: str
    has_block: bool
    error: str | None = None
    error_message: str | None = None
    exception: BaseException | None = None


def parse_frontmatter(text: str, *, yaml_loader: type[yaml.SafeLoader] = yaml.SafeLoader) -> ParsedFrontmatter:
    """Parse a ``---``-delimited YAML frontmatter block. Never raises."""
    stripped = text.lstrip(_BOM)
    lines = stripped.splitlines(keepends=True)
    if not lines or lines[0].strip() != _DELIMITER:
        return ParsedFrontmatter(mapping={}, body=text, has_block=False)

    for index, line in enumerate(lines[1:], start=1):
        if line.strip() != _DELIMITER:
            continue
        raw = "".join(lines[1:index])
        body = "".join(lines[index + 1 :])
        try:
            loaded = yaml.load(raw, Loader=yaml_loader)
        except yaml.YAMLError as exc:
            return ParsedFrontmatter(
                mapping={},
                body=body,
                has_block=True,
                error=ERROR_INVALID_YAML,
                error_message=f"invalid YAML frontmatter: {exc}",
                exception=exc,
            )
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            return ParsedFrontmatter(
                mapping={},
                body=body,
                has_block=True,
                error=ERROR_NOT_MAPPING,
                error_message="frontmatter must be a YAML mapping",
            )
        return ParsedFrontmatter(mapping=loaded, body=body, has_block=True)

    return ParsedFrontmatter(
        mapping={},
        body=text,
        has_block=False,
        error=ERROR_UNCLOSED,
        error_message="frontmatter is missing a closing delimiter",
    )


def split_frontmatter(text: str, *, strict: bool = False) -> tuple[dict[str, Any], str]:
    """Split ``text`` into ``(frontmatter_mapping, body)``.

    Lenient (default): absence, an unclosed block, or invalid YAML return
    ``({}, original_text)``; a complete block whose YAML is valid but not a
    mapping returns ``({}, body_after_block)``. Strict: any malformed block
    raises :class:`FrontmatterError` (absence still returns ``({}, text)``).
    """
    result = parse_frontmatter(text)
    if result.error is not None:
        if strict:
            raise FrontmatterError(
                result.error_message or "malformed frontmatter", code=result.error
            ) from result.exception
        if result.error == ERROR_NOT_MAPPING:
            return {}, result.body
        return {}, text
    if not result.has_block:
        return {}, text
    return result.mapping, result.body


def read_frontmatter(
    path: Path | str,
    *,
    strict: bool = False,
    project_root: Path | str | None = None,
) -> dict[str, Any] | None:
    """Read ``path`` and return its frontmatter mapping.

    Lenient (default): returns ``None`` when the file is unreadable, carries
    no complete frontmatter block, or the block is malformed. Strict: raises
    :class:`FrontmatterError` on read failure or a malformed block (absence
    of a block still returns ``None``).

    ``path`` is the read sink shared by many callers that pass *user-path-
    controllable* paths (config values, design-doc/DAG node paths, CLI args).
    When ``project_root`` is supplied, the path is resolved (symlinks followed)
    and confined to the root via :func:`codd.path_safety.resolve_project_path`
    *before* any read — defense-in-depth so an out-of-root file's frontmatter
    is never consumed as evidence even if the caller forgot to jail it. An
    escaping path is fail-closed: lenient → ``None`` (semantically identical to
    "not a readable in-root file"); strict → :class:`FrontmatterError` with
    ``code=read_error`` (an explicit signal callers can distinguish). When
    ``project_root`` is omitted the legacy behavior is preserved (no jail).
    """
    read_target: Path | str = path
    if project_root is not None:
        # Local import keeps codd.path_safety dependency-free (no codd imports)
        # and avoids any import cycle at module load time.
        from codd.path_safety import resolve_project_path

        confined = resolve_project_path(project_root, path)
        if confined is None:
            if strict:
                raise FrontmatterError(
                    f"path escapes project root: {path}", code=ERROR_READ
                )
            return None
        read_target = confined

    try:
        text = Path(read_target).read_text(encoding="utf-8", errors="ignore")
    except Exception as exc:
        if strict:
            raise FrontmatterError(f"failed to read file: {exc}", code=ERROR_READ) from exc
        return None

    result = parse_frontmatter(text)
    if result.error is not None:
        if strict:
            raise FrontmatterError(
                result.error_message or "malformed frontmatter", code=result.error
            ) from result.exception
        return None
    if not result.has_block:
        return None
    return result.mapping


def codd_block(
    frontmatter: Mapping[str, Any] | None, *, fallback_top_level: bool = False
) -> dict[str, Any] | None:
    """Return the nested ``codd:`` mapping from parsed frontmatter.

    CoDD-generated documents nest their metadata under a top-level ``codd:``
    key; legacy/flat documents put the same keys at the top level. With
    ``fallback_top_level=True`` the whole frontmatter mapping is returned
    when no nested ``codd:`` mapping exists.
    """
    if not isinstance(frontmatter, Mapping):
        return None
    nested = frontmatter.get("codd")
    if isinstance(nested, dict):
        return nested
    if isinstance(nested, Mapping):
        return dict(nested)
    if fallback_top_level:
        return frontmatter if isinstance(frontmatter, dict) else dict(frontmatter)
    return None


def has_operation_flow_mirror(frontmatter: Mapping[str, Any]) -> bool:
    return "operation_flow" in frontmatter or "operation_flow" in (codd_block(frontmatter) or {})


def design_operation_flow(
    document: ParsedFrontmatter | str, *, strict: bool = False,
) -> tuple[dict[str, Any] | None, Match[str] | None] | None:
    """Read the body declaration and its fence in a design without a mirror.

    Return None for documents outside that format. A design in that format
    without a body declaration returns (None, None).
    """
    if isinstance(document, str):
        try:
            document = parse_frontmatter(document)
        except Exception:
            return None
    metadata = codd_block(document.mapping) or {}
    doc_type = metadata.get("type")
    if (document.error or not isinstance(doc_type, str) or not doc_type.strip()
            or doc_type.strip().lower() in {"requirement", "requirements"}
            or has_operation_flow_mirror(document.mapping)):
        return None
    from codd.generator import _read_operation_flow_contract

    return _read_operation_flow_contract(document.body, strict=strict, tolerate_invalid_examples=not strict)


def with_design_operation_flow(
    document: ParsedFrontmatter | str, mapping: dict[str, Any],
) -> dict[str, Any]:
    """Present a body declaration to readers in the usual nested metadata shape."""
    declaration = design_operation_flow(document)
    if declaration is None or declaration[0] is None:
        return mapping
    return {**mapping, "codd": {**(codd_block(mapping) or {}), "operation_flow": declaration[0]}}


def render_frontmatter(mapping: dict[str, Any]) -> str:
    return f"---\n{yaml.safe_dump(mapping, allow_unicode=True, sort_keys=False)}---\n"


def design_reader_text(text: str, *, preserve_behavior_anchors: bool = False) -> str:
    """Present design text and the metadata formerly written to disk."""
    if not preserve_behavior_anchors:
        from codd.design_consistency import strip_behavior_anchors

        text = strip_behavior_anchors(text)
    try:
        parsed = parse_frontmatter(text)
    except Exception:
        return text
    # Text readers never reported on the declaration; its readers still do.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        declaration = design_operation_flow(parsed)
    if declaration is None or (flow := declaration[0]) is None:
        return text

    metadata = dict(parsed.mapping["codd"])
    restoration = {key: metadata.pop(key) for key in RESTORATION_METADATA_KEYS if key in metadata}
    metadata["operation_flow"] = flow
    metadata.update(restoration)
    return render_frontmatter({**parsed.mapping, "codd": metadata}) + parsed.body


def design_prompt_excerpt(text: str, limit: int) -> str:
    from codd.design_consistency import strip_behavior_anchors

    text = strip_behavior_anchors(text)
    if len(text) <= limit:
        return text
    try:
        parsed = parse_frontmatter(text)
    except Exception:
        return text[:limit]
    declaration = design_operation_flow(parsed)
    if declaration is None or (fence := declaration[1]) is None:
        return text[:limit]
    offset = len(text) - len(parsed.body)
    if offset + fence.end() <= limit:
        return text[:limit]
    return text[:min(limit, offset + fence.start())].rstrip() + "\n\n" + fence.group()


def frontmatter_or_yaml_payload(path: Path | str, *, design_flow: bool = False) -> dict[str, Any] | None:
    """Return a document's YAML payload: frontmatter for ``.md``, else whole file.

    Markdown files must carry a complete, valid frontmatter mapping; any
    other file is parsed as a whole-file YAML mapping (empty file → ``{}``).
    Returns ``None`` when the file is unreadable or the payload is not a
    mapping. Never raises.
    """
    path = Path(path)
    try:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    if path.suffix == ".md":
        result = parse_frontmatter(text)
        if not result.has_block or result.error is not None:
            return None
        mapping = dict(result.mapping)
        return with_design_operation_flow(result, mapping) if design_flow else mapping

    try:
        payload = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return None
    return dict(payload) if isinstance(payload, Mapping) else None


def as_list(value: Any) -> list[Any]:
    """Coerce a frontmatter value to a list: ``None`` → ``[]``, scalar → ``[scalar]``."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def apply_aliases(
    frontmatter: dict[str, Any],
    alias_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return frontmatter with configured alias keys copied to canonical keys.

    ``alias_map`` maps ``alias_key -> canonical_key`` (the
    ``extraction.frontmatter_alias`` mechanism). The canonical key always
    wins when both are present; alias keys are kept alongside the copy. The
    input mapping is never mutated.
    """
    if not isinstance(alias_map, Mapping) or not alias_map:
        return deepcopy(frontmatter)

    resolved = deepcopy(frontmatter)
    for alias_key, canonical_key in _normalized_alias_map(alias_map).items():
        if alias_key in resolved and canonical_key not in resolved:
            resolved[canonical_key] = deepcopy(resolved[alias_key])
    return resolved


def _normalized_alias_map(alias_map: Mapping[str, str]) -> dict[str, str]:
    return {
        str(alias_key).strip(): str(canonical_key).strip()
        for alias_key, canonical_key in alias_map.items()
        if str(alias_key).strip() and str(canonical_key).strip()
    }
