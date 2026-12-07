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

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import yaml

from codd.requirements_meta import extract_operation_flow_contract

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


def design_operation_flow(
    parsed: ParsedFrontmatter, *, frontmatter: dict[str, Any] | None = None, strict: bool = False,
) -> tuple[dict[str, Any], slice | None]:
    """Return the reader's metadata view and the YAML block's span in the body.

    The view uses the historical mirror's key, so downstream readers retain
    their existing source names. The parsed frontmatter is never mutated.
    """
    metadata = parsed.mapping if frontmatter is None else frontmatter
    nested = codd_block(metadata)
    kind = (nested or {}).get("type", metadata.get("type"))
    if parsed.error or kind in ("requirement", "requirements"):
        return metadata, None
    flow, block = extract_operation_flow_contract(parsed.body, strict=strict)
    if block is None:
        return metadata, None
    view = metadata.copy()
    view.pop("operation_flow", None)
    if nested is None:
        view["operation_flow"] = flow
    else:
        view["codd"] = {**nested, "operation_flow": flow}
    return view, block


def render_design_update(text: str, *, previous: str | None = None) -> str:
    """Drop mirrors on write and reject the loss of a flow in an AI update."""
    parsed = parse_frontmatter(text)
    view, block = design_operation_flow(parsed)
    if previous is not None:
        before, _ = design_operation_flow(parse_frontmatter(previous))
        if _has_operation_flow(before) and not _has_operation_flow(view):
            raise ValueError("AI update removed the operation_flow definition")
    if not (block and parsed.has_block):
        return text
    metadata = parsed.mapping
    nested = codd_block(metadata)
    removed = "operation_flow" in metadata
    metadata.pop("operation_flow", None)
    if nested is not None and "operation_flow" in nested:
        removed = True
        metadata["codd"] = {key: value for key, value in nested.items() if key != "operation_flow"}
    if not removed:
        return text
    newline = "\r\n" if "\r\n" in text[:len(text) - len(parsed.body)] else "\n"
    raw = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
    return f"---\n{raw}---\n".replace("\n", newline) + parsed.body


def _has_operation_flow(metadata: Mapping[str, Any]) -> bool:
    return any(
        isinstance(container.get("operation_flow"), Mapping)
        for container in (metadata, codd_block(metadata) or {})
    )


def design_prompt_excerpt(text: str, limit: int) -> str:
    """Keep the operational definition intact when clipping a design prompt."""
    if len(text) <= limit:
        return text
    parsed = parse_frontmatter(text)
    _, block = design_operation_flow(parsed)
    body_start = len(text) - len(parsed.body)
    if block is None or body_start + block.stop <= limit:
        return text[:limit]
    block_start = body_start + block.start
    if block_start < limit:
        return text[:block_start] + parsed.body[block]
    return text[:limit].rstrip() + "\n\n" + parsed.body[block]


def frontmatter_or_yaml_payload(path: Path | str, *, design: bool = False) -> dict[str, Any] | None:
    """Return a document's YAML payload: frontmatter for ``.md``, else whole file.

    Markdown files must carry a valid frontmatter mapping or, when ``design``
    is enabled, an operation flow in the body. Other files are read as
    whole-file YAML mappings (empty file → ``{}``).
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
        if result.error is not None:
            return None
        mapping, block = design_operation_flow(result) if design else (result.mapping, None)
        return dict(mapping) if result.has_block or block else None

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
