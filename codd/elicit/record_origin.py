"""Account for the sources of records in opt-in greenfield runs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from codd.deployment.providers.ai_command import AiCommandError
from codd.design_consistency import strip_behavior_anchors
from codd.elicit.decisions import _MAX_ATTEMPTS, _ai_failure_message
from codd.elicit.engine import ElicitEngine
from codd.elicit.finding import Finding
from codd.path_safety import resolve_project_path
from codd.requirement_appendix import PROVISIONAL_DECISIONS_PATH, read_requirement_appendix


_TEMPLATES = Path(__file__).parent / "templates"


@dataclass(frozen=True)
class RecordOrigin:
    record: str
    origin: str
    quote: str
    note: str
    document: str = ""


def origin_prompt(context: str, *, design: bool) -> str:
    template = "record_origin_design.md" if design else "record_origin_requirements.md"
    return (_TEMPLATES / template).read_text(encoding="utf-8") + "\n" + context


def document_context(documents: dict[str, str]) -> str:
    return "\n\n".join(f'<document path="{path}">\n{text}\n</document>' for path, text in documents.items())


def requirement_documents(
    project_root: Path, config: dict[str, Any], *, use_required_artifacts: bool,
) -> dict[str, str]:
    """Read the requirements consumed by plan and, when enabled, artifact selection."""
    from codd.planner import _load_requirement_documents

    project_root = project_root.resolve()
    documents = {
        (project_root / doc.path).resolve().relative_to(project_root).as_posix(): doc.content
        for doc in _load_requirement_documents(project_root, config)
    }
    if use_required_artifacts:
        from codd.lexicon import ProjectLexicon
        from codd.required_artifact_requirements import read_requirement_snapshot
        from codd.required_artifacts_deriver import (
            RequiredArtifactsDeriver,
            _optional_file_bytes,
            _saved_accounted_artifact_report,
            accounted_lexicon_path,
            lexicon_data_from_yaml,
            requirement_docs_from_lexicon,
        )

        lexicon_path = accounted_lexicon_path(project_root)
        data = lexicon_data_from_yaml((_optional_file_bytes(lexicon_path) or b"").decode("utf-8"))
        saved = _saved_accounted_artifact_report(data, ProjectLexicon(data), select_if_unaccounted_empty=True)
        if saved is None:
            deriver = RequiredArtifactsDeriver(project_root, warn=lambda _: None)
            try:
                paths = deriver._accounted_requirement_paths(requirement_docs_from_lexicon(data))
            except FileNotFoundError:
                paths = []
            for path in paths:
                relative = path.resolve().relative_to(project_root).as_posix()
                if relative not in documents:
                    try:
                        content, _ = read_requirement_snapshot(path)
                    except (OSError, UnicodeDecodeError):
                        continue
                    documents[relative] = content

    appendix_path = PROVISIONAL_DECISIONS_PATH.as_posix()
    if appendix_path not in documents and (appendix := read_requirement_appendix(project_root)) is not None:
        documents[appendix_path] = appendix
    return documents


def design_documents(project_root: Path) -> dict[str, str]:
    """Read the design outputs declared in wave_config."""
    from codd.config import load_project_config
    from codd.generator import _load_wave_artifacts

    project_root = project_root.resolve()
    config = load_project_config(project_root)
    if not config.get("wave_config"):
        return {}
    documents = {}
    for artifact in _load_wave_artifacts(config):
        confined = resolve_project_path(project_root, artifact.output)
        if confined is None:
            raise ValueError(f"Design document is outside the project: {artifact.output}")
        relative = confined.relative_to(project_root).as_posix()
        if relative not in documents:
            documents[relative] = strip_behavior_anchors(confined.read_text(encoding="utf-8"))
    return documents


def account_record_origins(
    project_root: Path,
    engine: ElicitEngine,
    prompt: str,
    documents: dict[str, str],
    *,
    design: bool,
) -> list[RecordOrigin]:
    """Use elicit's invocation and validation retry budget for an inventory."""
    normalized = [" ".join(text.split()) for text in documents.values()]
    feedback = ""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        request = prompt + (f"\n\nValidation feedback from the previous attempt:\n{feedback}" if feedback else "")
        try:
            raw = engine.invoke(request, project_root)
        except AiCommandError as exc:
            feedback = _ai_failure_message("AI command could not return record origins", exc)
            continue
        except UnicodeError:
            feedback = "Record origins reply could not be read as UTF-8 text."
            continue
        try:
            records, missing_quotes = _validate_origins(raw, normalized, design=design)
        except ValueError as exc:
            feedback = str(exc)
            continue
        if not design or not missing_quotes or attempt == _MAX_ATTEMPTS:
            return records
        feedback = "Quoted text was not found in the design documents for: " + ", ".join(missing_quotes)
    location = "design" if design else "requirements"
    raise ValueError(
        f"Could not verify {location} record origins after {_MAX_ATTEMPTS} attempts. {feedback}"
    )


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Record origins reply contains a duplicate JSON key.")
        result[key] = value
    return result


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"Record origins reply is not valid JSON: {token} is not a JSON value.")


def _validate_origins(
    raw: str, documents: list[str], *, design: bool,
) -> tuple[list[RecordOrigin], list[str]]:
    try:
        payload = json.loads(raw, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("Record origins reply is not valid JSON.") from None
    rows = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON object with a 'records' array.")
    if payload.keys() != {"records"}:
        raise ValueError("Record origins reply must contain only the 'records' key.")

    positive = "designed" if design else "stated"
    fields = ("record", "origin", "quote", "note", "document") if design else ("record", "origin", "quote", "note")
    allowed_fields = set(fields)
    records = []
    missing_quotes = []
    seen = set()
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict) or row.keys() != allowed_fields or any(
            not isinstance(value, str) for value in row.values()
        ):
            raise ValueError(f"Record row {number} must provide text fields {', '.join(fields)} and no other keys.")
        item = RecordOrigin(**row)
        for value in row.values():
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"Record row {number} must contain valid UTF-8 text.") from None
        name = " ".join(item.record.split())
        if not name or name in seen:
            raise ValueError(f"Record row {number} must have a nonempty, unique name.")
        seen.add(name)
        if item.origin not in {positive, "derived", "unspecified"}:
            raise ValueError(f"Record row {number} origin must be {positive}, derived, or unspecified.")
        if item.origin == "derived" and not item.note.strip():
            raise ValueError(f"Record row {number} must name the deriving operation in note.")
        if item.origin == positive:
            quote = " ".join(item.quote.split())
            if not quote or not any(quote in text for text in documents):
                missing_quotes.append(name)
                reason = "Quoted text was not found in the design documents." if design else (
                    "Quoted text was not found in the requirements or provisional decisions."
                )
                item = replace(item, origin="unspecified", note=f"{reason} {item.note}".rstrip())
        records.append(replace(item, record=name))
    return records, missing_quotes


def missing_producer_finding(item: RecordOrigin) -> Finding:
    name = item.record
    # Words keep their letters and digits; a symbol that distinguishes two names
    # (``C++`` / ``C#``) is kept as its code point, so an id depends on the name alone,
    # never on which other records were reported with it. Plain separators are dropped.
    tokens = re.findall(r"[^\W_]+|[^\w\s()\[\]{},.;:'\"/\\-]", name.lower())
    canonical = "_".join(
        token.removesuffix("s") if token.isalnum() else f"x{ord(token):x}" for token in tokens
    ).strip("_")
    slug = canonical[:48]
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return Finding(
        id=f"record_origin_{slug or 'record'}_{digest}",
        kind="missing_producer",
        severity="high",
        name=f"{name}: origin unspecified",
        question=(
            f"How do instances of '{name}' come to exist in a running system: who creates or supplies them, "
            "and by what means that the delivered application provides? Saying that they are preconfigured, seeded, "
            "or provided by deployment does not answer the question unless the means is named."
        ),
        details={"record": name, "closest_text": item.quote, "note": item.note},
        rationale="Operations rely on these records, and the requirements name no way for them to come to exist.",
    )


def missing_producer_findings(items: list[RecordOrigin]) -> list[Finding]:
    """One finding per id. Names that normalise to the same id are one record:
    the first is asked about and the other spellings are carried in its details."""
    findings: dict[str, Finding] = {}
    for item in items:
        finding = missing_producer_finding(item)
        kept = findings.setdefault(finding.id, finding)
        if kept is not finding and item.record != kept.details["record"]:
            kept.details.setdefault("also_reported_as", []).append(item.record)
    return list(findings.values())
