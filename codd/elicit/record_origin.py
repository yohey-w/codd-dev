"""Account for the sources of records in opt-in greenfield runs."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path

from codd.deployment.providers.ai_command import AiCommandError
from codd.elicit.decisions import MAX_PROVISIONAL_ATTEMPTS, _ai_failure_message, _load_json_reply
from codd.elicit.engine import ElicitEngine
from codd.elicit.finding import Finding
from codd.path_safety import resolve_project_path
from codd.requirement_appendix import PROVISIONAL_DECISIONS_PATH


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


def design_documents(project_root: Path) -> dict[str, str]:
    """Read the full design bundle, including planned Markdown outside docs/."""
    from codd.config import load_project_config
    from codd.generator import _load_wave_artifacts

    project_root = project_root.resolve()
    try:
        config = load_project_config(project_root)
    except FileNotFoundError:
        config = {}
    paths = set((project_root / "docs").rglob("*.md"))
    paths.update(project_root / name for name in ("design.md", "DESIGN.md") if (project_root / name).is_file())
    if config.get("wave_config"):
        paths.update(
            project_root / artifact.output
            for artifact in _load_wave_artifacts(config)
            if artifact.output.endswith(".md")
        )
    requirement_files = {Path("docs/requirements.md"), Path("requirements.md"), Path("REQUIREMENTS.md")}
    documents = {}
    for path in sorted(paths):
        confined = resolve_project_path(project_root, path)
        if confined is None:
            raise ValueError(f"Design document is outside the project: {path}")
        relative = confined.relative_to(project_root)
        if PROVISIONAL_DECISIONS_PATH.parent in relative.parents or relative in requirement_files:
            continue
        documents[relative.as_posix()] = confined.read_text(encoding="utf-8")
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
    normalized = {path: " ".join(text.split()) for path, text in documents.items()}
    feedback = ""
    for _ in range(MAX_PROVISIONAL_ATTEMPTS):
        request = prompt + (f"\n\nValidation feedback from the previous attempt:\n{feedback}" if feedback else "")
        try:
            raw = engine.invoke(request, project_root)
        except AiCommandError as exc:
            feedback = _ai_failure_message("AI command could not return record origins", exc)
            continue
        try:
            return _validate_origins(raw, normalized, design=design)
        except ValueError as exc:
            feedback = str(exc)
    location = "design" if design else "requirements"
    raise ValueError(
        f"Could not verify {location} record origins after {MAX_PROVISIONAL_ATTEMPTS} attempts. {feedback}"
    )


def _validate_origins(raw: str, documents: dict[str, str], *, design: bool) -> list[RecordOrigin]:
    try:
        payload = _load_json_reply(raw)
    except (ValueError, RecursionError):
        raise ValueError("Record origins reply is not valid JSON.") from None
    rows = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON object with a 'records' array.")

    positive = "designed" if design else "stated"
    fields = ("record", "origin", "quote", "note", "document") if design else ("record", "origin", "quote", "note")
    records = []
    seen = set()
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict) or any(not isinstance(row.get(key), str) for key in fields):
            raise ValueError(f"Record row {number} must provide text fields {', '.join(fields)}.")
        item = RecordOrigin(**{key: row[key] for key in fields})
        for key in fields:
            try:
                row[key].encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError(f"Record row {number} must contain valid UTF-8 text.") from None
        name = " ".join(item.record.split())
        if not name or name in seen:
            raise ValueError(f"Record row {number} must have a nonempty, unique name.")
        seen.add(name)
        if item.origin not in {positive, "derived", "unspecified"}:
            raise ValueError(f"Record row {number} origin must be {positive}, derived, or unspecified.")
        if item.origin != "unspecified":
            quote = " ".join(item.quote.split())
            sources = (documents.get(item.document, ""),) if design else documents.values()
            if not quote or not any(quote in text for text in sources):
                if not design and item.origin == "derived":
                    raise ValueError(f"Record row {number} has a derived quote absent from the requirements.")
                reason = "Quoted text was not found in the named design document." if design else (
                    "Quoted text was not found in the requirements or provisional decisions."
                )
                item = replace(item, origin="unspecified", note=f"{reason} {item.note}".rstrip())
        records.append(replace(item, record=name))
    return records


def missing_producer_finding(item: RecordOrigin) -> Finding:
    name = item.record
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:48]
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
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
