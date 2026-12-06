"""Convert between stored operation metadata and its Markdown representation."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import re
from typing import Any

import yaml

from codd.design_consistency import StrictDesignLoader
from codd.frontmatter import codd_block, parse_frontmatter


OPERATION_FLOW_NOTICE = "See frontmatter for the operation flow."
OPERATION_FLOW_FENCE = re.compile(r"```(?:yaml|yml)\s*\n(?P<body>.*?)\n```", re.IGNORECASE | re.DOTALL)
_NOTICE_LINE = re.compile(rf"(?m)^{re.escape(OPERATION_FLOW_NOTICE)}[ \t]*(?=\r?$)")
_MODEL_HEADING = re.compile(r"(?m)^### Operational Behavior Model[ \t]*(?=\r?$)")


def operation_flow_blocks(
    body: str, *, strict: bool = False,
) -> Iterator[tuple[re.Match[str], dict[str, Any], list[Any]]]:
    """Find YAML fences declaring operation_flow in either accepted location."""
    for match in OPERATION_FLOW_FENCE.finditer(body):
        yaml_body = match.group("body")
        try:
            loader = StrictDesignLoader if strict else yaml.SafeLoader
            payload = yaml.load(yaml_body, Loader=loader)
        except (TypeError, ValueError, yaml.YAMLError) as exc:
            if strict and re.search(r"(?m)^\s*operation_flow\s*:", yaml_body):
                raise ValueError(f"Invalid operation_flow YAML: {exc}") from exc
            continue
        if not isinstance(payload, dict):
            continue
        entries = [mapping["operation_flow"] for mapping in (payload, payload.get("codd"))
                   if isinstance(mapping, dict) and "operation_flow" in mapping]
        if entries:
            yield match, payload, entries


def operation_flow_metadata(frontmatter: dict[str, Any]) -> dict[str, Any]:
    """Select the existing operation key's location, or the normal write location."""
    metadata = codd_block(frontmatter, fallback_top_level=True)
    assert metadata is not None
    if "operation_flow" in frontmatter and "operation_flow" not in metadata:
        return frontmatter
    return metadata


def body_with_operation_flow(body: str, frontmatter: dict[str, Any]) -> str:
    """Show the operation declaration to callers consuming Markdown body text."""
    flow = operation_flow_metadata(frontmatter).get("operation_flow")
    if not isinstance(flow, Mapping) or next(operation_flow_blocks(body), None) is not None:
        return body

    newline = "\r\n" if "\r\n" in body else "\n"
    declaration = yaml.safe_dump(
        {"operation_flow": dict(flow)}, allow_unicode=True, sort_keys=False, width=float("inf"),
    )
    fence = f"```yaml\n{declaration}```".replace("\n", newline)
    if notice := _NOTICE_LINE.search(body):
        return body[:notice.start()] + fence + body[notice.end():]
    if heading := _MODEL_HEADING.search(body):
        return body[:heading.end()] + newline * 2 + fence + newline + body[heading.end():]
    return body + (newline if body.endswith(newline) else newline * 2) + fence + newline


def compact_operation_flow_document(text: str) -> str:
    """Remove the body copy after the writer has lifted and validated the flow."""
    document = parse_frontmatter(text)
    blocks = list(operation_flow_blocks(document.body, strict=True))
    if not blocks:
        return text
    if len(blocks) != 1 or len(blocks[0][2]) != 1:
        raise ValueError("Only one operation_flow body declaration is allowed")
    match, payload, [flow] = blocks[0]
    if set(payload) != {"operation_flow"} and not (
        set(payload) == {"codd"} and set(payload["codd"]) == {"operation_flow"}
    ):
        raise ValueError("The operation_flow YAML block must contain only operation_flow")
    stored_flow = operation_flow_metadata(document.mapping).get("operation_flow")
    if not isinstance(flow, dict) or not isinstance(stored_flow, dict):
        return text

    # The legacy parser also recognizes inline backticks. Require a whole fence
    # before removing anything so adjacent prose or another fence stays intact.
    start = document.body.rfind("\n", 0, match.start()) + 1
    closing_suffix = document.body[match.end():].partition("\n")[0]
    if document.body[start:match.start()].strip() or closing_suffix.strip():
        raise ValueError("The operation_flow YAML block must use standalone fence lines")
    prefix = text.removesuffix(document.body)
    return prefix + document.body[:start] + OPERATION_FLOW_NOTICE + document.body[match.end():]
