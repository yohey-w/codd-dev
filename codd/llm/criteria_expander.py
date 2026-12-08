"""Dynamic completion criteria expansion helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any, ClassVar, Literal, Mapping

import yaml

from codd.config import load_project_config
from codd.dag import Node
from codd.deployment.providers.ai_command import SubprocessAiCommand
from codd.deployment.providers.ai_command_factory import get_ai_command
from codd.frontmatter import design_reader_text, has_operation_flow_mirror, with_design_operation_flow
from codd.path_safety import resolve_project_path
from codd.requirements_meta import normalize_operation_flow, operation_flow_operations


CriteriaSource = Literal["static", "expected_node", "expected_edge", "user_journey", "v_model", "coverage_axis"]
CriteriaSeverity = Literal["critical", "high", "medium", "info"]

ALLOWED_SOURCES: set[str] = {"static", "expected_node", "expected_edge", "user_journey", "v_model", "coverage_axis"}
ALLOWED_SEVERITIES: set[str] = {"critical", "high", "medium", "info"}
DEFAULT_TEMPLATE = Path(__file__).with_name("templates") / "criteria_expand_meta.md"


@dataclass(frozen=True)
class CriteriaItem:
    id: str
    text: str
    source: CriteriaSource
    source_ref: str
    severity: CriteriaSeverity
    axis_type: str = ""
    variant_id: str = ""

    def __post_init__(self) -> None:
        _require_text(self.id, "id")
        _require_text(self.text, "text")
        _require_text(self.source_ref, "source_ref")
        if self.source not in ALLOWED_SOURCES:
            raise ValueError(f"invalid criteria source: {self.source}")
        if self.severity not in ALLOWED_SEVERITIES:
            raise ValueError(f"invalid criteria severity: {self.severity}")
        if self.source == "coverage_axis":
            _require_text(self.axis_type, "axis_type")
            _require_text(self.variant_id, "variant_id")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "CriteriaItem":
        source = _literal_source(str(payload.get("source") or "").strip())
        axis_type = str(payload.get("axis_type") or "").strip()
        variant_id = str(payload.get("variant_id") or payload.get("variant") or "").strip()
        source_ref = str(payload.get("source_ref") or "").strip()
        if source == "coverage_axis" and not source_ref and axis_type and variant_id:
            source_ref = f"{axis_type}:{variant_id}"
        return cls(
            id=str(payload.get("id") or "").strip(),
            text=str(payload.get("text") or payload.get("description") or "").strip(),
            source=source,
            source_ref=source_ref or str(payload.get("source") or "").strip(),
            severity=_literal_severity(str(payload.get("severity") or "medium").strip()),
            axis_type=axis_type,
            variant_id=variant_id,
        )


@dataclass(frozen=True)
class ExpandedCriteria:
    task_id: str
    static_items: list[CriteriaItem]
    dynamic_items: list[CriteriaItem]
    coverage_summary: dict[str, Any] = field(default_factory=dict)
    provider_id: str = ""
    generated_at: str = ""
    input_sha256: str = ""

    def __post_init__(self) -> None:
        _require_text(self.task_id, "task_id")
        _ensure_unique_ids([*self.static_items, *self.dynamic_items])

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "static_items": [item.to_dict() for item in self.static_items],
            "dynamic_items": [item.to_dict() for item in self.dynamic_items],
            "coverage_summary": dict(self.coverage_summary),
            "provider_id": self.provider_id,
            "generated_at": self.generated_at,
            "input_sha256": self.input_sha256,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ExpandedCriteria":
        return cls(
            task_id=str(payload.get("task_id") or "").strip(),
            static_items=[CriteriaItem.from_dict(item) for item in _mappings(payload.get("static_items", []))],
            dynamic_items=[CriteriaItem.from_dict(item) for item in _mappings(payload.get("dynamic_items", []))],
            coverage_summary=_mapping_dict(payload.get("coverage_summary")),
            provider_id=str(payload.get("provider_id") or ""),
            generated_at=str(payload.get("generated_at") or ""),
            input_sha256=str(payload.get("input_sha256") or ""),
        )


@dataclass(frozen=True)
class TaskCriteriaSource:
    task_id: str
    static_criteria: list[str]
    path: Path | None = None


class CriteriaExpander(ABC):
    provider_name: ClassVar[str]

    @abstractmethod
    def expand(
        self,
        task_id: str,
        static_criteria: list[str],
        design_docs: list[Node],
        expected_extractions: list[dict[str, Any]],
        project_context: dict[str, Any],
    ) -> ExpandedCriteria:
        """Expand static checklist text into full criteria."""


CRITERIA_EXPANDERS: dict[str, type[CriteriaExpander]] = {}


def register_criteria_expander(name: str):
    registry_name = name.strip()
    if not registry_name:
        raise ValueError("criteria expander name is required")

    def decorator(cls: type[CriteriaExpander]) -> type[CriteriaExpander]:
        if not issubclass(cls, CriteriaExpander):
            raise TypeError("registered criteria expander must subclass CriteriaExpander")
        CRITERIA_EXPANDERS[registry_name] = cls
        return cls

    return decorator


@register_criteria_expander("subprocess_ai_command")
class SubprocessAiCommandCriteriaExpander(CriteriaExpander):
    provider_name = "subprocess_ai_command"

    def __init__(
        self,
        ai_command: Any | None = None,
        provider_id: str | None = None,
        project_root: Path | str | None = None,
        cache_dir: Path | str | None = None,
        model: str | None = None,
        use_cache: bool = True,
        template_path: Path | str | None = None,
    ) -> None:
        self.ai_command = ai_command
        self._provider_id = provider_id
        self.project_root = Path(project_root) if project_root is not None else None
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.model = model
        self.use_cache = use_cache
        self.template_path = Path(template_path) if template_path is not None else DEFAULT_TEMPLATE

    def expand(
        self,
        task_id: str,
        static_criteria: list[str],
        design_docs: list[Node],
        expected_extractions: list[dict[str, Any]],
        project_context: dict[str, Any],
    ) -> ExpandedCriteria:
        project_root = _context_root(project_context, self.project_root)
        config = _load_config(project_root)
        model = str(project_context.get("model") or self.model or "") or None
        input_sha = expansion_input_sha256(task_id, design_docs, expected_extractions, project_context)
        cache_path = expanded_criteria_cache_path(project_root, task_id, self.cache_dir)
        use_cache = bool(project_context.get("use_cache", self.use_cache))
        if use_cache:
            cached = read_expanded_criteria_cache(cache_path, input_sha)
            if cached is not None:
                return cached

        adapter = self._adapter(project_root, config)
        provider_id = str(project_context.get("provider_id") or self._resolve_provider_id(adapter, model))
        prompt = build_criteria_expand_prompt(
            task_id=task_id,
            static_criteria=static_criteria,
            design_docs=design_docs,
            expected_extractions=expected_extractions,
            project_context=project_context,
            template_path=self.template_path,
        )
        raw_output = self._invoke(adapter, prompt, model)
        dynamic_items, coverage_summary = parse_dynamic_items(raw_output)
        result = ExpandedCriteria(
            task_id=task_id,
            static_items=static_criteria_items(static_criteria),
            dynamic_items=dynamic_items,
            coverage_summary=coverage_summary,
            provider_id=provider_id,
            generated_at=_utc_now(),
            input_sha256=input_sha,
        )
        write_expanded_criteria(cache_path, result)
        return result

    def _adapter(self, project_root: Path, config: Mapping[str, Any] | None) -> Any:
        if self.ai_command is None:
            return get_ai_command(config, project_root, command_override=_criteria_expand_command(config))
        if isinstance(self.ai_command, str):
            return SubprocessAiCommand(
                command=self.ai_command,
                project_root=project_root,
                config=config,
            )
        return self.ai_command

    def _invoke(self, adapter: Any, prompt: str, model: str | None) -> str:
        if hasattr(adapter, "invoke"):
            try:
                return str(adapter.invoke(prompt, model=model))
            except TypeError:
                return str(adapter.invoke(prompt))
        if callable(adapter):
            return str(adapter(prompt))
        raise TypeError("ai_command must be callable or expose invoke()")

    def _resolve_provider_id(self, adapter: Any, model: str | None) -> str:
        if self._provider_id:
            return self._provider_id
        provider_id = getattr(adapter, "provider_id", None)
        if callable(provider_id):
            try:
                return str(provider_id(model=model))
            except TypeError:
                return str(provider_id())
        return self.provider_name


def static_criteria_items(static_criteria: list[str]) -> list[CriteriaItem]:
    return [
        CriteriaItem(
            id=f"static_{index:03d}",
            text=text.strip(),
            source="static",
            source_ref=f"completion_criteria[{index - 1}]",
            severity="critical",
        )
        for index, text in enumerate(static_criteria, start=1)
        if text.strip()
    ]


def build_criteria_expand_prompt(
    *,
    task_id: str,
    static_criteria: list[str],
    design_docs: list[Node],
    expected_extractions: list[dict[str, Any]],
    project_context: Mapping[str, Any] | None = None,
    template_path: Path | str = DEFAULT_TEMPLATE,
) -> str:
    context = project_context or {}
    template = Path(template_path).read_text(encoding="utf-8")
    replacements = {
        "{task_id}": task_id,
        "{static_criteria_json}": _stable_json(static_criteria),
        "{design_doc_bundle}": _stable_json(_design_doc_records(design_docs, context)),
        "{expected_extraction_json}": _stable_json(expected_extractions),
        "{project_context_json}": _stable_json(_prompt_context(context)),
        "{coverage_axes_hint}": coverage_axes_hint(context, design_docs),
        "{operation_flow_hint}": operation_flow_hint(context, design_docs),
    }
    for token, value in replacements.items():
        template = template.replace(token, value)
    return template


def parse_dynamic_items(raw_output: str) -> tuple[list[CriteriaItem], dict[str, Any]]:
    payload = json.loads(_strip_json_fence(raw_output))
    if isinstance(payload, Mapping) and isinstance(payload.get("expanded_criteria"), Mapping):
        payload = payload["expanded_criteria"]
    if isinstance(payload, list):
        entries: Any = payload
        coverage_summary: dict[str, Any] = {}
    elif isinstance(payload, Mapping):
        entries = payload.get("dynamic_items", [])
        coverage_summary = _mapping_dict(payload.get("coverage_summary"))
    else:
        raise ValueError("criteria expansion output must be a JSON object or list")

    dynamic_items: list[CriteriaItem] = []
    for item in _mappings(entries):
        parsed = CriteriaItem.from_dict(item)
        if parsed.source == "static":
            raise ValueError("dynamic_items must not contain source=static")
        dynamic_items.append(parsed)
    _ensure_unique_ids(dynamic_items)
    return dynamic_items, coverage_summary


def expansion_input_sha256(
    task_id: str,
    design_docs: list[Node],
    expected_extractions: list[dict[str, Any]],
    project_context: Mapping[str, Any] | None = None,
) -> str:
    context = project_context or {}
    payload = {
        "task_id": task_id,
        "design_docs": _design_doc_records(design_docs, context),
        "expected_extractions": expected_extractions,
        "coverage_axes": _coverage_axes_records(context, design_docs),
        "operation_flow": _operation_flow_records(context, design_docs),
    }
    return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()


def expanded_criteria_cache_path(
    project_root: Path | str,
    task_id: str,
    cache_dir: Path | str | None = None,
) -> Path:
    base_dir = Path(cache_dir) if cache_dir is not None else Path(project_root) / ".codd" / "expanded_criteria"
    return base_dir / f"{_safe_name(task_id)}.yaml"


def read_expanded_criteria(path: Path | str) -> ExpandedCriteria:
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(payload, Mapping):
        raise ValueError("expanded criteria cache must contain a mapping")
    return ExpandedCriteria.from_dict(payload)


def read_expanded_criteria_cache(path: Path | str, input_sha256: str) -> ExpandedCriteria | None:
    try:
        cached = read_expanded_criteria(path)
    except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
        return None
    if cached.input_sha256 != input_sha256:
        return None
    return cached


def write_expanded_criteria(path: Path | str, criteria: ExpandedCriteria) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        yaml.safe_dump(criteria.to_dict(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )


def load_task_criteria(project_root: Path | str, task: str) -> TaskCriteriaSource:
    task_path = find_task_yaml(project_root, task)
    if task_path is None:
        return TaskCriteriaSource(task_id=_task_id_from_text(task), static_criteria=[], path=None)

    payload = yaml.safe_load(task_path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, Mapping):
        raise ValueError(f"task YAML must contain a mapping: {task_path}")
    return TaskCriteriaSource(
        task_id=str(payload.get("task_id") or payload.get("id") or _task_id_from_text(task)).strip(),
        static_criteria=_extract_static_criteria(payload),
        path=task_path,
    )


def find_task_yaml(project_root: Path | str, task: str) -> Path | None:
    # ``task`` may be an explicit file path (user-path-controllable). Jail it through
    # the shared path_safety closure before reading: an absolute out-of-root path,
    # a ``../`` traversal, or an in-root symlink escaping the tree must not be picked
    # up as the task YAML (path-escape leak). Out-of-root → fall through to the
    # confined directory search below; in-root explicit paths resolve unchanged.
    raw = Path(task).expanduser()
    jailed = resolve_project_path(project_root, raw)
    if jailed is not None and jailed.is_file():
        return jailed

    roots = _unique_paths([Path(project_root).resolve(), Path.cwd().resolve()])
    names = _task_file_names(task)
    dirs = (Path("."), Path(".codd/tasks"), Path("codd/tasks"), Path("queue/tasks"), Path("tasks"))

    for root in roots:
        for directory in dirs:
            for name in names:
                candidate = root / directory / name
                if candidate.is_file():
                    return candidate.resolve()

    for root in roots:
        for directory in dirs[1:]:
            base = root / directory
            if not base.is_dir():
                continue
            for candidate in sorted([*base.glob("*.yaml"), *base.glob("*.yml")]):
                try:
                    payload = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
                except (OSError, yaml.YAMLError):
                    continue
                if isinstance(payload, Mapping) and str(payload.get("task_id") or payload.get("id") or "") == task:
                    return candidate.resolve()
    return None


def load_design_docs(project_root: Path | str, paths: list[Path | str] | tuple[Path | str, ...]) -> list[Node]:
    root = Path(project_root).resolve()
    doc_paths = [Path(path).expanduser() for path in paths]
    if not doc_paths:
        doc_paths = sorted((root / "docs" / "design").glob("**/*.md"))

    nodes: list[Node] = []
    for path in doc_paths:
        # Each design-doc path is user-path-controllable (CLI --design-doc / config).
        # Jail through the shared path_safety closure so an absolute out-of-root
        # path, a ``../`` traversal, or an in-root symlink escaping the tree is not
        # read as design evidence (path-escape false-green). Out-of-root → skip.
        resolved = resolve_project_path(root, path)
        if resolved is None or not resolved.is_file():
            continue
        node_path = resolved.relative_to(root).as_posix()
        nodes.append(
            Node(
                id=node_path,
                kind="design_doc",
                path=node_path,
                attributes={"content": resolved.read_text(encoding="utf-8")},
            )
        )
    return nodes


def load_expected_extractions(
    paths: list[Path | str] | tuple[Path | str, ...],
    project_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    loaded: list[dict[str, Any]] = []
    for path_value in paths:
        path = Path(path_value)
        # When a project_root is supplied, jail each expected-extraction path
        # through the shared path_safety closure: an absolute out-of-root path,
        # a ``../`` traversal, or an in-root symlink escaping the tree must not be
        # read as expected-artifact evidence (path-escape leak). Out-of-root → skip.
        # When project_root is omitted the behaviour is unchanged (backward compat).
        if project_root is not None:
            resolved = resolve_project_path(project_root, path)
            if resolved is None:
                continue
            path = resolved
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(payload, Mapping) and isinstance(payload.get("expected_extractions"), list):
            loaded.extend(_mappings(payload["expected_extractions"]))
            continue
        if isinstance(payload, Mapping) and (
            "expected_nodes" in payload or "expected_edges" in payload or "source_design_doc" in payload
        ):
            loaded.append(dict(payload))
            continue
        if isinstance(payload, list):
            loaded.extend(_mappings(payload))
            continue
        raise ValueError(f"expected extraction file has unsupported shape: {path}")
    return loaded


def evaluate_expanded_criteria(criteria: ExpandedCriteria) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    for item in [*criteria.static_items, *criteria.dynamic_items]:
        failures = _criteria_item_failures(item)
        details.append(
            {
                **item.to_dict(),
                "status": "FAIL" if failures else "PASS",
                "failures": failures,
            }
        )

    pass_count = sum(1 for detail in details if detail["status"] == "PASS")
    fail_count = len(details) - pass_count
    return {
        "task_id": criteria.task_id,
        "provider_id": criteria.provider_id,
        "generated_at": criteria.generated_at,
        "input_sha256": criteria.input_sha256,
        "static_count": len(criteria.static_items),
        "dynamic_count": len(criteria.dynamic_items),
        "total": len(details),
        "pass_count": pass_count,
        "fail_count": fail_count,
        "items": details,
    }


def _criteria_item_failures(item: CriteriaItem) -> list[str]:
    failures: list[str] = []
    for key, value in item.to_dict().items():
        if key in {"axis_type", "variant_id"} and item.source != "coverage_axis":
            continue
        if not str(value).strip():
            failures.append(f"{key} is required")
    if item.source == "coverage_axis":
        if not item.axis_type.strip():
            failures.append("axis_type is required")
        if not item.variant_id.strip():
            failures.append("variant_id is required")
    if item.source not in ALLOWED_SOURCES:
        failures.append("source is invalid")
    if item.severity not in ALLOWED_SEVERITIES:
        failures.append("severity is invalid")
    return failures


def coverage_axes_hint(context: Mapping[str, Any] | None, design_docs: list[Node] | None = None) -> str:
    axes = _coverage_axes_records(context or {}, design_docs or [])
    if not axes:
        return "[]"
    return yaml.safe_dump(axes, sort_keys=False, allow_unicode=True).strip()


def warn_if_operation_flow_unused(
    config: Mapping[str, Any] | None,
    design_docs: list[Node] | None = None,
    stream=None,
) -> bool:
    """Emit a WARNING when operation_flow is declared in design docs but
    ``ai_commands.impl_step_derive`` is unset.

    Returns True when a warning was emitted, False otherwise. The warning text
    is generic — it does not name any project-specific entity or page — so it
    is safe to call from any CoDD code path.

    Triggered when:
        - One or more provided ``design_docs`` declare ``operation_flow``
          (via Node.attributes or via the context's ``operation_flow`` key), AND
        - ``config['ai_commands']['impl_step_derive']`` is missing/empty.

    The warning is written to ``stream`` (default: ``sys.stderr``).
    """

    import sys as _sys

    cfg = config or {}
    operations = _operation_flow_records(cfg, design_docs or [])
    if not operations:
        return False

    ai_commands = cfg.get("ai_commands") if isinstance(cfg, Mapping) else None
    impl_step_derive = None
    if isinstance(ai_commands, Mapping):
        candidate = ai_commands.get("impl_step_derive")
        if isinstance(candidate, str) and candidate.strip():
            impl_step_derive = candidate.strip()
    if impl_step_derive:
        return False

    # FIX-5 (Fable5 ts-v9 Secondary 3): the derive step defaults to the session/base
    # ``ai_command`` when ``impl_step_derive`` is unset (see
    # ``implementer._load_or_derive_implementation_steps``), so a configured base
    # command ALSO satisfies the injection path. Warn ONLY when NEITHER exists —
    # otherwise the warning fires on every run of a project that set just ``ai_command``.
    base_command = cfg.get("ai_command") if isinstance(cfg, Mapping) else None
    if isinstance(base_command, str) and base_command.strip():
        return False

    out = stream if stream is not None else _sys.stderr
    print(
        "WARNING: operation_flow is declared in design docs, but "
        "ai_commands.impl_step_derive is not set in codd.yaml. "
        "operation_flow_hint will not be injected into LLM prompts and the "
        "declared UI patterns may not influence generation. Set "
        "ai_commands.impl_step_derive to enable the injection path.",
        file=out,
    )
    return True


def operation_flow_hint(context: Mapping[str, Any] | None, design_docs: list[Node] | None = None) -> str:
    operations = _operation_flow_records(context or {}, design_docs or [])
    if not operations:
        return ""

    lines = ["## Declared operations (operation_flow)"]
    for operation in operations:
        lines.append(f"- {_format_operation_flow_item(operation)}")
    lines.extend(
        [
            "",
            "Use these operations as a hard guide to decide UI page structure.",
            "Each operation with ui_pattern in {master_detail, drilldown} typically needs a dedicated route/page.",
        ]
    )
    return "\n".join(lines)


def _extract_static_criteria(payload: Mapping[str, Any]) -> list[str]:
    for key in ("completion_criteria", "acceptance_criteria", "criteria"):
        if key in payload:
            return _criteria_lines(payload[key])
    description = payload.get("description") or payload.get("purpose") or ""
    if isinstance(description, str):
        parsed = _criteria_from_description(description)
        if parsed:
            return parsed
    return []


def _criteria_lines(value: Any) -> list[str]:
    if isinstance(value, str):
        return _list_lines(value)
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, Mapping):
        return [str(item).strip() for item in value.values() if str(item).strip()]
    return []


def _criteria_from_description(description: str) -> list[str]:
    active = False
    collected: list[str] = []
    for line in description.splitlines():
        if re.search(r"(completion|acceptance|完了条件)", line, re.IGNORECASE):
            active = True
            continue
        if active and re.match(r"^\s*#{1,6}\s+", line):
            break
        if active:
            collected.extend(_markdown_bullet_lines(line))
    if collected:
        return collected
    return [item for line in description.splitlines() for item in _checkbox_lines(line)]


def _list_lines(text: str) -> list[str]:
    values = []
    for line in text.splitlines():
        match = re.match(r"^\s*[-*]\s*(?:\[[ xX]\]\s*)?(?P<text>.+?)\s*$", line)
        if match:
            values.append(match.group("text").strip())
        elif line.strip():
            values.append(line.strip())
    return values


def _markdown_bullet_lines(text: str) -> list[str]:
    match = re.match(r"^\s*[-*]\s*(?:\[[ xX]\]\s*)?(?P<text>.+?)\s*$", text)
    return [match.group("text").strip()] if match else []


def _checkbox_lines(text: str) -> list[str]:
    match = re.match(r"^\s*[-*]\s*\[[ xX]\]\s*(?P<text>.+?)\s*$", text)
    return [match.group("text").strip()] if match else []


def _strip_json_fence(raw_output: str) -> str:
    text = raw_output.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _design_doc_records(design_docs: list[Node], context: Mapping[str, Any]) -> list[dict[str, Any]]:
    project_root = _context_root(context, None)
    records: list[dict[str, Any]] = []
    for node in design_docs:
        records.append(
            {
                "id": node.id,
                "kind": node.kind,
                "path": node.path,
                "content": design_reader_text(_node_content(node, project_root)),
                "attributes": {key: value for key, value in node.attributes.items() if key != "content"},
            }
        )
    return records


def _node_content(node: Node, project_root: Path) -> str:
    content = node.attributes.get("content")
    if content is not None:
        return str(content)
    if not node.path:
        return ""
    # ``node.path`` is a user-controllable design-doc reference (DAG node path /
    # CLI --design-doc / config evidence). Jail it through the shared path_safety
    # closure before reading its body as completion evidence: an absolute
    # out-of-root path, a ``../`` traversal, or an in-root symlink escaping the
    # tree would otherwise leak an off-root file into the criteria prompt (a
    # path-escape false-green). Out-of-root → treated as no content (skip, never
    # crash); in-root paths are read unchanged.
    candidate = resolve_project_path(project_root, node.path)
    if candidate is not None and candidate.is_file():
        return candidate.read_text(encoding="utf-8")
    return ""


def _prompt_context(context: Mapping[str, Any]) -> dict[str, Any]:
    allowed_keys = ("task_path", "project_name", "language", "model")
    return {key: context[key] for key in allowed_keys if key in context}


def _coverage_axes_records(context: Mapping[str, Any], design_docs: list[Node]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    records.extend(_axes_from_context(context))
    records.extend(_axes_from_project_lexicon(context))
    records.extend(_axes_from_design_docs(design_docs, _context_root(context, None)))
    return _dedupe_axis_records(records)


def _operation_flow_records(context: Mapping[str, Any], design_docs: list[Node]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    records.extend(_operations_from_context(context))
    records.extend(_operations_from_project_config(context))
    records.extend(_operations_from_design_docs(design_docs, _context_root(context, None)))
    return _dedupe_operation_records(records)


def _operations_from_context(context: Mapping[str, Any]) -> list[dict[str, Any]]:
    values: list[Any] = [context.get("operation_flow")]
    nested = context.get("project_context")
    if isinstance(nested, Mapping):
        values.append(nested.get("operation_flow"))
    return [operation for value in values for operation in operation_flow_operations(value)]


def _operations_from_project_config(context: Mapping[str, Any]) -> list[dict[str, Any]]:
    project_root = _context_root(context, None)
    try:
        config = load_project_config(project_root)
    except (FileNotFoundError, ValueError):
        return []
    return operation_flow_operations(config.get("operation_flow"))


def _operations_from_design_docs(design_docs: list[Node], project_root: Path) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    for node in design_docs:
        operations.extend(operation_flow_operations(node.attributes.get("operation_flow")))
        operations.extend(_operations_from_frontmatter(_node_content(node, project_root)))
    return operations


def _operations_from_frontmatter(content: str) -> list[dict[str, Any]]:
    if not content.startswith("---"):
        return []
    parts = content.split("---", 2)
    if len(parts) < 3:
        return []
    try:
        payload = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return []
    if not isinstance(payload, Mapping):
        return []
    if not has_operation_flow_mirror(payload):
        payload = with_design_operation_flow(content, payload)
    codd_meta = payload.get("codd")
    if not isinstance(codd_meta, Mapping):
        codd_meta = {}
    operation_flow = normalize_operation_flow(
        payload.get("operation_flow", codd_meta.get("operation_flow")),
        source="design_doc.operation_flow",
    )
    return operation_flow_operations(operation_flow)


def _axes_from_context(context: Mapping[str, Any]) -> list[dict[str, Any]]:
    direct = context.get("coverage_axes")
    if direct is None and isinstance(context.get("project_context"), Mapping):
        direct = context["project_context"].get("coverage_axes")  # type: ignore[index]
    return [dict(item) for item in _mapping_items(direct)]


def _axes_from_project_lexicon(context: Mapping[str, Any]) -> list[dict[str, Any]]:
    project_root = _context_root(context, None)
    # Lexicon paths come from context (codd.yaml ``lexicon_path`` /
    # ``project_lexicon_path``) — user-path-controllable. Jail every candidate
    # through the shared path_safety closure so an absolute out-of-root path, a
    # ``../`` traversal, or an in-root symlink escaping the tree cannot read an
    # off-root lexicon's coverage_axes into the prompt (path-escape leak).
    # Out-of-root candidates are dropped; the in-root default is unchanged.
    raw_candidates: list[Path | str] = []
    for key in ("project_lexicon_path", "lexicon_path"):
        value = context.get(key)
        if isinstance(value, str) and value.strip():
            raw_candidates.append(value)
    raw_candidates.append("project_lexicon.yaml")

    candidates = [
        resolved
        for candidate in raw_candidates
        if (resolved := resolve_project_path(project_root, candidate)) is not None
    ]

    for path in _unique_paths(candidates):
        if not path.is_file():
            continue
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(payload, Mapping):
            return [dict(item) for item in _mapping_items(payload.get("coverage_axes"))]
    return []


def _axes_from_design_docs(design_docs: list[Node], project_root: Path) -> list[dict[str, Any]]:
    axes: list[dict[str, Any]] = []
    for node in design_docs:
        axes.extend(dict(item) for item in _mapping_items(node.attributes.get("coverage_axes")))
        axes.extend(_axes_from_frontmatter(_node_content(node, project_root)))
    return axes


def _axes_from_frontmatter(content: str) -> list[dict[str, Any]]:
    if not content.startswith("---"):
        return []
    parts = content.split("---", 2)
    if len(parts) < 3:
        return []
    try:
        payload = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return []
    if not isinstance(payload, Mapping):
        return []
    return [dict(item) for item in _mapping_items(payload.get("coverage_axes"))]


def _mapping_items(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _dedupe_axis_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        axis_type = str(record.get("axis_type") or "").strip()
        variants = record.get("variants")
        variant_ids = ",".join(
            str(item.get("id") or item.get("variant_id") or "").strip()
            for item in _mapping_items(variants)
        )
        key = (axis_type, variant_ids)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(record)
    return deduped


def _dedupe_operation_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for record in records:
        key = tuple(
            str(record.get(field) or "").strip()
            for field in ("id", "actor", "verb", "target", "parent", "ui_pattern")
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(record)
    return deduped


def _format_operation_flow_item(operation: Mapping[str, Any]) -> str:
    operation_id = str(operation.get("id") or operation.get("target") or "operation").strip()
    core = [
        str(operation.get("actor") or "").strip(),
        str(operation.get("verb") or "").strip(),
        str(operation.get("target") or "").strip(),
    ]
    core_text = " / ".join(item for item in core if item)
    qualifiers: list[str] = []
    parent = str(operation.get("parent") or "").strip()
    if parent:
        qualifiers.append(f"parent={parent}")
    scope_chain = operation.get("scope_chain")
    if isinstance(scope_chain, list) and scope_chain:
        qualifiers.append("chain=[" + ", ".join(str(item) for item in scope_chain) + "]")
    if qualifiers:
        core_text = f"{core_text}, {', '.join(qualifiers)}" if core_text else ", ".join(qualifiers)
    ui_pattern = str(operation.get("ui_pattern") or "").strip()
    suffix = f" - {ui_pattern}" if ui_pattern else ""
    return f"{operation_id} ({core_text}){suffix}" if core_text else f"{operation_id}{suffix}"


def _load_config(project_root: Path) -> Mapping[str, Any] | None:
    try:
        return load_project_config(project_root)
    except (FileNotFoundError, ValueError):
        return None


def _criteria_expand_command(config: Mapping[str, Any] | None) -> str | None:
    ai_commands = config.get("ai_commands") if isinstance(config, Mapping) else None
    if isinstance(ai_commands, Mapping):
        command = ai_commands.get("criteria_expand")
        if isinstance(command, str) and command.strip():
            return command
    return None


def _context_root(context: Mapping[str, Any] | None, fallback: Path | None) -> Path:
    if context and context.get("project_root"):
        return Path(str(context["project_root"])).resolve()
    if fallback is not None:
        return fallback.resolve()
    return Path.cwd().resolve()


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._") or "task"


def _task_file_names(task: str) -> list[str]:
    raw = Path(task).name
    names = [raw]
    if not raw.endswith((".yaml", ".yml")):
        names.extend([f"{raw}.yaml", f"{raw}.yml"])
    return list(dict.fromkeys(names))


def _task_id_from_text(task: str) -> str:
    raw = Path(task).stem if task.endswith((".yaml", ".yml")) else task
    return raw.strip() or "task"


def _unique_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = path.as_posix()
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _literal_source(value: str) -> CriteriaSource:
    if value not in ALLOWED_SOURCES:
        raise ValueError(f"invalid criteria source: {value}")
    return value  # type: ignore[return-value]


def _literal_severity(value: str) -> CriteriaSeverity:
    if value not in ALLOWED_SEVERITIES:
        raise ValueError(f"invalid criteria severity: {value}")
    return value  # type: ignore[return-value]


def _mappings(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("expected a list of mappings")
    result: list[Mapping[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("expected a list of mappings")
        result.append(item)
    return result


def _mapping_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _ensure_unique_ids(items: list[CriteriaItem]) -> None:
    seen: set[str] = set()
    for item in items:
        if item.id in seen:
            raise ValueError(f"duplicate criteria id: {item.id}")
        seen.add(item.id)


def _require_text(value: str, field_name: str) -> None:
    if not str(value).strip():
        raise ValueError(f"{field_name} is required")


def _stable_json(value: Any) -> str:
    return json.dumps(_json_ready(value), ensure_ascii=False, sort_keys=True, indent=2)


def _json_ready(value: Any) -> Any:
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, Mapping):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


__all__ = [
    "CRITERIA_EXPANDERS",
    "CriteriaExpander",
    "CriteriaItem",
    "ExpandedCriteria",
    "SubprocessAiCommandCriteriaExpander",
    "TaskCriteriaSource",
    "build_criteria_expand_prompt",
    "coverage_axes_hint",
    "operation_flow_hint",
    "warn_if_operation_flow_unused",
    "evaluate_expanded_criteria",
    "expanded_criteria_cache_path",
    "expansion_input_sha256",
    "find_task_yaml",
    "load_design_docs",
    "load_expected_extractions",
    "load_task_criteria",
    "parse_dynamic_items",
    "read_expanded_criteria",
    "read_expanded_criteria_cache",
    "register_criteria_expander",
    "static_criteria_items",
    "write_expanded_criteria",
]
