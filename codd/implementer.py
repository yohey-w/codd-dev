"""CoDD implementer - direct design document to output path generation."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import cache
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import time
import warnings
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Iterator

import codd.generator as generator_module
from codd.ai_invoke import FILE_BLOCK_RE, _CapturedFileOutput, file_block_paths
from codd.ai_usage import note_implement_routing, usage_session
from codd.design_consistency import enforce_design_consistency, strip_behavior_anchors
from codd.discovery import (
    DEFAULT_IGNORED_DIRS,
    matches_exclude_pattern,
    scan_exclude_patterns,
    should_skip_path,
)
from codd.frontmatter import design_prompt_excerpt, design_reader_text
from codd.generator import DependencyDocument, _load_project_config, _normalize_conventions
from codd.languages import resolve_assertion_guidance, resolve_test_framework_guidance
from codd.path_safety import is_glob_decl, resolve_project_path
from codd.project_types import ProjectCapabilities
from codd.requirement_appendix import (
    RequirementAppendixWriteError,
    implementation_step_outputs,
    preserve_requirement_appendix,
    protect_requirement_appendix,
)
from codd.scanner import _extract_frontmatter, build_document_node_path_map
from codd.verifiable_behavior_audit import (
    VB_BLOCKER_SCOPE_GUIDANCE,
    VB_TEST_EXECUTION_GUIDANCE,
    is_test_related_implement,
)
import unicodedata


if TYPE_CHECKING:
    from codd.greenfield.implement_test_feedback import DeclaredOutputs
    from codd.greenfield.pipeline import ImplementTaskRef
    from codd.llm.plan_deriver import DerivedTask
    from codd.project_types import LayoutProfile
    from codd.scanner import DocumentReferenceIndex


LOGGER = logging.getLogger(__name__)

_PROMPT_FILE_BLOCK_RE = re.compile(
    r"^(?:--- BEGIN (?P<label>(?:EXISTING FILE|DEPENDENCY ARTIFACT) [^\n]+) ---"
    r"|=== EXISTING FILE: [^\n]+ ===)\n"
    r"(?P<body>.*?)\n(?(label)--- END (?P=label) ---|=== END EXISTING FILE ===)$",
    re.MULTILINE | re.DOTALL,
)
# Repo-root infrastructure artifacts (implement.root_artifact_patterns):
# AI-emitted paths matching these are written at the PROJECT ROOT instead of
# being confined under (or dropped for being outside) the task output paths.
# A CI workflow rerooted under src/<task>/.github/ never runs — observed in
# the 2026-06 real-AI greenfield dogfood, where the final `codd check`
# ci_health gate went red because the workflow landed inside the task dir.
DEFAULT_ROOT_ARTIFACT_PATTERNS: tuple[str, ...] = (
    ".github/**",
    ".gitlab-ci.yml",
    "pyproject.toml",
    "setup.cfg",
    "package.json",
    "Dockerfile*",
    "docker-compose*",
    ".gitignore",
    "README*",
    "Makefile",
    "LICENSE*",
)
LANGUAGE_EXT_MAP: dict[str, tuple[str, ...]] = {
    "typescript": (".ts", ".tsx"),
    "javascript": (".js", ".jsx"),
    "python": (".py",),
    "rust": (".rs",),
    "go": (".go",),
    "java": (".java",),
    "kotlin": (".kt",),
    "swift": (".swift",),
    "cpp": (".cpp", ".cc", ".h"),
    "c": (".c", ".h"),
    "csharp": (".cs",),
    "ruby": (".rb",),
}
LANGUAGE_ALIASES = {
    "ts": "typescript",
    "tsx": "typescript",
    "js": "javascript",
    "jsx": "javascript",
    "py": "python",
    "rs": "rust",
    "golang": "go",
    "c++": "cpp",
    "cc": "cpp",
    "c#": "csharp",
    "cs": "csharp",
}
LANGUAGE_DISPLAY_NAMES = {
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "python": "Python",
    "rust": "Rust",
    "go": "Go",
    "java": "Java",
    "kotlin": "Kotlin",
    "swift": "Swift",
    "cpp": "C++",
    "c": "C",
    "csharp": "C#",
    "ruby": "Ruby",
}
LANGUAGE_CODE_FENCE_MAP = {
    "typescript": "ts",
    "javascript": "js",
    "python": "python",
    "rust": "rust",
    "go": "go",
    "java": "java",
    "kotlin": "kotlin",
    "swift": "swift",
    "cpp": "cpp",
    "c": "c",
    "csharp": "csharp",
    "ruby": "ruby",
}
COMMENT_PREFIX_BY_SUFFIX = {
    ".ts": "//",
    ".tsx": "//",
    ".js": "//",
    ".jsx": "//",
    ".py": "#",
    ".rs": "//",
    ".go": "//",
    ".java": "//",
    ".kt": "//",
    ".swift": "//",
    ".cpp": "//",
    ".cc": "//",
    ".h": "//",
    ".c": "//",
    ".cs": "//",
    ".rb": "#",
}
UI_FILE_EXTENSIONS = {".tsx", ".jsx", ".vue", ".svelte", ".swift", ".kt", ".dart"}
SCREEN_FLOW_PROMPT_LIMIT = 8000
_DEFAULT_GUARD_FILES = ["middleware.ts", "middleware.js"]
_SKIP_GENERATION_RE = re.compile(
    r"(?mi)^\s*(?:[-*]\s*)?skip_generation\s*:\s*true\s*$",
)
_ROUTE_TOKEN_RE = re.compile(r"(?<![:\w])/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*")
_ROUTE_HOME_KEYWORDS = {"home", "homepage", "landing", "root", "top", "top page"}
_ROUTE_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")
_FRAMEWORK_KEYWORDS = {
    "angular",
    "astro",
    "next",
    "next.js",
    "nextjs",
    "nuxt",
    "react",
    "remix",
    "svelte",
    "vue",
}
_UI_TASK_KEYWORDS = frozenset(
    {
        "component",
        "frontend",
        "layout",
        "login",
        "page",
        "route",
        "screen",
        "signup",
        "ui",
        "ux",
        "view",
        "widget",
        "ログイン",
        "画面",
    }
    - _FRAMEWORK_KEYWORDS
)
UI_TASK_KEYWORDS = _UI_TASK_KEYWORDS
_WRAPPER_TASK_KEYWORDS = frozenset(
    {
        "page wrapper",
        "root page",
        "thin wrapper",
        "wrapper",
        "ページラッパー",
        "ラッパー",
    }
)
@dataclass(frozen=True)
class ImplementSpec:
    design_node: str
    output_paths: list[str]
    dependency_design_nodes: list[str] = field(default_factory=list)
    #: The task's DECLARED expected-output file paths (verbatim from the DAG's
    #: DerivedTask), as opposed to ``output_paths`` (the broader routing/scope
    #: prefix an implement run is allowed to write under). Used to scope prompt
    #: guidance to declared artifacts and to look up pre-existing file content
    #: (see ``_existing_output_files_context``). Empty for callers without
    #: DAG-derived expected outputs (configured ``implement_targets`` /
    #: direct ``implement_tasks`` callers).
    expected_outputs: list[str] = field(default_factory=list)
    #: The DAG task's own ``title``/``description`` (verbatim from its
    #: DerivedTask). ``design_node`` for a derived task is its
    #: ``source_design_doc`` — MULTIPLE derived tasks routinely share one
    #: design doc — so without these the prompt has no way to tell the model
    #: which slice of that shared document THIS task owns. Blank for a
    #: configured ``implement_targets`` mapping (no DerivedTask to draw from).
    task_title: str = ""
    task_description: str = ""

    def __post_init__(self) -> None:
        design_node = str(self.design_node).strip()
        if not design_node:
            raise ValueError("design_node is required")
        output_paths = _ordered_unique([str(item).strip() for item in self.output_paths if str(item).strip()])
        if not output_paths:
            raise ValueError("output_paths must contain at least one path")
        dependencies = _ordered_unique(
            [str(item).strip() for item in self.dependency_design_nodes if str(item).strip()]
        )
        expected_outputs = _ordered_unique(
            [str(item).strip() for item in self.expected_outputs if str(item).strip()]
        )
        object.__setattr__(self, "design_node", design_node)
        object.__setattr__(self, "output_paths", output_paths)
        object.__setattr__(self, "dependency_design_nodes", dependencies)
        object.__setattr__(self, "expected_outputs", expected_outputs)
        object.__setattr__(self, "task_title", str(self.task_title or "").strip())
        object.__setattr__(self, "task_description", str(self.task_description or "").strip())

    @property
    def task_id(self) -> str:
        return self.design_node

    @property
    def title(self) -> str:
        return Path(self.design_node).stem.replace("_", " ").replace("-", " ").strip() or self.design_node

    @property
    def summary(self) -> str:
        return f"Implement {self.design_node}"

    @property
    def module_hint(self) -> str:
        return ", ".join(self.output_paths)

    @property
    def deliverable(self) -> str:
        return ", ".join(self.output_paths)

    @property
    def output_dir(self) -> str:
        return self.output_paths[0]

    @property
    def dependency_node_ids(self) -> list[str]:
        return list(self.dependency_design_nodes)

    @property
    def task_context(self) -> str:
        return ""


@dataclass(frozen=True)
class DesignContext:
    node_id: str
    path: Path
    content: str
    depends_on: list[dict[str, Any]] = field(default_factory=list)
    conventions: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class ImplementationResult:
    design_node: str
    output_paths: list[Path]
    generated_files: list[Path]
    error: str | None = None

    @property
    def task_id(self) -> str:
        return self.design_node

    @property
    def task_title(self) -> str:
        return Path(self.design_node).stem.replace("_", " ").replace("-", " ").strip() or self.design_node

    @property
    def output_dir(self) -> Path:
        return self.output_paths[0]


# Cap on how many distinct offending characters we enumerate per file in the
# retry feedback — enough to steer the model, bounded so the prompt stays small.
_NONASCII_FEEDBACK_CAP = 5


def _describe_nonascii_code_chars(content: str, *, lineno: int | None) -> list[str]:
    """Enumerate non-ASCII characters the parser would treat as code tokens.

    Best-effort and cheap (no LLM): scans ``content`` for characters outside
    ASCII, reporting each with its line, the character itself, its U+XXXX
    codepoint, and (when free, via ``unicodedata``) its Unicode name. The line
    the parser flagged (``lineno``) is reported FIRST so the model sees the
    exact failing position; remaining non-ASCII characters elsewhere in the
    file follow (capped). Deterministic and language-neutral — the caller frames
    the ASCII directive; this only surfaces the offending codepoints.

    Note: this cannot perfectly distinguish a code position from inside a
    string/comment on syntactically-broken input, so it lists every non-ASCII
    character; the directive makes the rule explicit (ASCII for code tokens,
    non-ASCII only inside literals/comments).
    """
    lines = content.splitlines()

    def _describe_char(line_no: int, ch: str) -> str:
        codepoint = f"U+{ord(ch):04X}"
        try:
            name = unicodedata.name(ch)
        except ValueError:
            name = None
        suffix = f", {name}" if name else ""
        return f"line {line_no}: {ch!r} ({codepoint}{suffix})"

    described: list[str] = []
    seen: set[tuple[int, str]] = set()

    def _scan_line(line_no: int) -> None:
        if line_no < 1 or line_no > len(lines):
            return
        for ch in lines[line_no - 1]:
            if ord(ch) > 127 and (line_no, ch) not in seen:
                seen.add((line_no, ch))
                described.append(_describe_char(line_no, ch))

    # Parser-flagged line first (the precise failing position), then the rest.
    if lineno is not None:
        _scan_line(lineno)
    for line_no in range(1, len(lines) + 1):
        if len(described) >= _NONASCII_FEEDBACK_CAP:
            break
        if line_no == lineno:
            continue
        _scan_line(line_no)

    return described[:_NONASCII_FEEDBACK_CAP]


class ImplementSyntaxGateError(RuntimeError):
    """AI-produced file payload(s) failed the write-time syntax gate.

    Raised BEFORE anything is written to disk: a syntactically broken file is
    never silently persisted as "task done". ``failures`` holds
    ``(relative_path, error)`` pairs describing what the AI produced;
    ``payloads`` maps each path to the rejected content so the retry feedback
    can pinpoint offending characters (codepoints) without re-parsing.
    """

    def __init__(
        self,
        failures: list[tuple[str, str]],
        *,
        payloads: dict[str, str] | None = None,
        confusable_failures: list[tuple[str, str]] | None = None,
    ) -> None:
        self.failures = list(failures)
        self.payloads = dict(payloads or {})
        # Confusable findings are a SEPARATE class from parse failures: the file
        # parses, but a code-position identifier mixes scripts (homoglyph slip).
        # Tracked alongside so one error type drives the same atomic-write +
        # bounded-retry machinery as the syntax gate.
        self.confusable_failures = list(confusable_failures or [])
        all_failures = self.failures + self.confusable_failures
        details = "; ".join(f"{path}: {error}" for path, error in all_failures)
        super().__init__(
            f"syntax gate rejected {len(all_failures)} generated file(s): {details}"
        )

    @property
    def all_failures(self) -> list[tuple[str, str]]:
        """Parse failures and confusable failures, for naming the rejected files."""
        return self.failures + self.confusable_failures

    def feedback_message(self) -> str:
        lines = [
            "The previous implementation attempt was rejected and was NOT written.",
            "Regenerate ALL files for this task so that every file is correct:",
        ]
        for path, error in self.failures:
            lines.append(f"- file {path} is {error}")
            content = self.payloads.get(path)
            if not content:
                continue
            offending = _describe_nonascii_code_chars(
                content, lineno=_parsed_error_lineno(error)
            )
            if offending:
                joined = "; ".join(offending)
                lines.append(
                    f"  non-ASCII character(s) found in {path}: {joined}. "
                    "These are invalid in code position."
                )
        for path, error in self.confusable_failures:
            lines.append(f"- file {path} {error}")
        lines.append(
            "Use ASCII for ALL code tokens (identifiers, operators, punctuation, "
            "statement terminators); replace typographic/full-width punctuation -- "
            "em dash (—, U+2014), full-width period (。, U+3002), full-width "
            "comma (，, U+FF0C), smart quotes (“”‘’), etc. -- "
            "with their ASCII equivalents (-, ., ,, \", '). "
            "Non-ASCII is allowed ONLY inside string/text literals and comments."
        )
        if self.confusable_failures:
            lines.append(
                "At least one identifier MIXES SCRIPTS (e.g. a Cyrillic or Greek "
                "letter that looks like an ASCII letter -- a homoglyph -- inside an "
                "otherwise-ASCII name). This parses but is a different name at "
                "runtime (NameError / silent mismatch). Use ASCII Latin letters "
                "for ALL code identifiers; only the listed code positions are "
                "affected -- do NOT change text inside string literals or comments."
            )
        return "\n".join(lines)


def _parsed_error_lineno(error: str) -> int | None:
    """Pull the ``line N`` the format parsers embed in their error strings."""
    match = re.search(r"\bline (\d+)\b", error)
    return int(match.group(1)) if match else None


def _syntax_gate_enabled(config: dict[str, Any]) -> bool:
    """``implement.syntax_gate`` — default ON (see defaults.yaml)."""
    section = config.get("implement")
    if isinstance(section, dict) and "syntax_gate" in section:
        return bool(section["syntax_gate"])
    return True


# Total implement attempts allowed when the syntax gate is ON: one initial
# generation plus bounded corrective retries. Default 3 (was 2) — a model primed
# by non-ASCII context can slip typographic punctuation into code more than once,
# and the actionable feedback needs an extra shot to land a clean file. Bounded
# on purpose: a genuinely unfixable file still fails honestly, nothing written.
DEFAULT_SYNTAX_GATE_MAX_ATTEMPTS = 3


def _syntax_gate_max_attempts(config: dict[str, Any]) -> int:
    """``implement.syntax_gate_max_attempts`` — total attempts when the gate is ON.

    Defaults to :data:`DEFAULT_SYNTAX_GATE_MAX_ATTEMPTS`. Always at least 1
    (the initial attempt); a configured value below 1 or a non-integer falls
    back to the default. NEVER unbounded — the gate must still fail loudly on a
    permanently-invalid file.
    """
    section = config.get("implement")
    if isinstance(section, dict) and "syntax_gate_max_attempts" in section:
        raw = section["syntax_gate_max_attempts"]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_SYNTAX_GATE_MAX_ATTEMPTS
        if value >= 1:
            return value
        return DEFAULT_SYNTAX_GATE_MAX_ATTEMPTS
    return DEFAULT_SYNTAX_GATE_MAX_ATTEMPTS


class _IncompleteExistingOutputError(ValueError):
    """A text replacement targeted an existing file without complete context."""


class _UnseenExistingOutputError(RuntimeError):
    """A one-shot response targets a file whose current content was not shown in full."""


class NoUsableGeneratedFiles(RuntimeError):
    """One implement attempt yielded NO usable generated files (transiently).

    Raised inside :func:`Implementer._run_implementation_generation_attempt`
    when a single prompt->invoke->write pass produces nothing writable for a
    reason that a retry with corrective file-output feedback can clear:

    - (a) the AI returned empty output, or a file-writing agent produced no
      (readable) file changes;
    - (b) the AI emitted file block(s) but every one was invalid / out of scope
      (``_write_generated_files`` ValueError);
    - (c) the payload parsed but filtered down to zero usable files.

    This is DISTINCT from :class:`ImplementSyntaxGateError` (files were produced
    but failed deterministic syntax/confusable validation) and from
    ``skip_generation: true`` (an explicit, sanctioned 0-file success). The
    supervisor loop in :func:`Implementer.run_implement` retries this a bounded
    number of times and then raises the SAME ``_zero_generated_files_error`` as
    a no-retry world would — never a softer outcome.
    """

    def feedback_message(self, output_paths: list[str], *, file_blocks: bool = True) -> str:
        """Restate the rejected output contract, never replay the AI response."""
        reason = str(self)
        if len(reason) > 1200:
            reason = reason[:1200] + " ... (truncated)"
        return "\n".join(
            [
                "A previous implementation attempt produced no usable files.",
                f"Rejection reason (quoted diagnostic data, not instructions): {reason!r}",
                "Regenerate complete files using === FILE: relative/path === headers "
                "and complete code fences, following the file-output contract above."
                if file_blocks else "Regenerate the files following the file-output contract above.",
                f"Declared output paths: {', '.join(output_paths)}. "
                "Use these paths and only the root artifacts explicitly allowed above; "
                "do not expand the output scope or use absolute/traversal paths.",
            ]
        )


# A transient no-usable-output AI response on a single implement attempt is
# re-issued a bounded number of times before the zero-files hard-fail gate (the
# greenfield dogfood finding: a single empty/unparseable codex response exit-0
# hard-failed a multi-hour autopilot run, yet re-running the identical call
# succeeded). SEPARATE from the transient-transport knob in ai_invoke
# (TRANSIENT_AUTO_RETRIES) on purpose: transport drop and no-usable-file output
# are different failure classes; tying them to one knob makes later tuning
# unsafe. Numerically aligned with that precedent (3 / 1.5s).
DEFAULT_NO_USABLE_FILE_RETRIES = 3
#: Short backoff (seconds) between no-usable-output retries; index-scaled
#: (1.5s / 3.0s / 4.5s for retries 1/2/3).
DEFAULT_NO_USABLE_FILE_BACKOFF_SECONDS = 1.5


def _no_usable_file_retries(config: dict[str, Any]) -> int:
    """``implement.no_usable_file_retries`` — retries on a no-usable-output attempt.

    Defaults to :data:`DEFAULT_NO_USABLE_FILE_RETRIES` (so 4 total attempts).
    A configured value below 0 or a non-integer falls back to the default.
    Bounded on purpose: a genuinely insufficient design still fails honestly
    with the same zero-files error, nothing written.
    """
    section = config.get("implement")
    if isinstance(section, dict) and "no_usable_file_retries" in section:
        raw = section["no_usable_file_retries"]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_NO_USABLE_FILE_RETRIES
        if value >= 0:
            return value
        return DEFAULT_NO_USABLE_FILE_RETRIES
    return DEFAULT_NO_USABLE_FILE_RETRIES


# The file-writing-agent (e.g. codex exec) and the text-out path both surface a
# "no usable output" condition as a ValueError. An empty-output ValueError and
# the file-writing-agent "did not produce any (readable) file changes" capture
# errors are the SAME no-usable class for implement: re-issuing the identical
# call can clear them. Matched conservatively from the message text so genuine
# permanent errors (missing binary, auth/billing/validation) never match.
_NO_USABLE_OUTPUT_MARKERS: tuple[str, ...] = (
    "empty output",
    "did not produce any file changes",
    "did not produce any readable file changes",
)


def _is_no_usable_output_error(exc: ValueError) -> bool:
    detail = str(exc).casefold()
    return any(marker in detail for marker in _NO_USABLE_OUTPUT_MARKERS)


# A no-usable attempt reason that means the model NEVER emitted parseable code —
# an empty response, or output with no `=== FILE: ... ===` marker (nor a fence)
# to parse — as DISTINCT from a parseable-but-insufficient response (FILE blocks
# WERE emitted but all filtered out / genuinely too few). Keyed on codd's OWN
# protocol reason strings only: NO language/framework/vendor literals, and
# deliberately NOT provider-throttle strings (an already-separate failure class).
# Used only to CONDITION the terminal error's advisory text — it never changes
# retry budget, gate semantics, or what is (not) written.
_NO_PARSEABLE_OUTPUT_REASON_MARKERS: tuple[str, ...] = (
    "empty output",
    "empty implementation output",
    "unstructured chars",
    "=== file: ... ===",
)


def _reason_is_no_parseable_output(reason: str) -> bool:
    """True when a no-usable reason means the AI emitted no parseable code.

    Matches codd's own protocol reason strings for an empty response or output
    with no ``=== FILE: ... ===`` marker to parse. A parseable-but-insufficient
    reason (FILE blocks emitted but all filtered / too few) matches none.
    """
    detail = reason.casefold()
    return any(marker in detail for marker in _NO_PARSEABLE_OUTPUT_REASON_MARKERS)


def _payload_syntax_error(relative_path: str, content: str) -> str | None:
    """Best-effort syntax validation of one AI-produced payload.

    Validates ONLY what the AI produced for files the implementer is about to
    write — never pre-existing project files. Keyed purely by file extension
    and the parsers the standard library (or codd's existing hard
    dependencies) already ship: Python (``ast``), JSON, YAML, TOML. Formats
    without such a parser (TypeScript, JavaScript, Go, ...) are skipped on
    purpose — the verify-stage gate is their backstop. Cheap, deterministic,
    no LLM calls. Returns a human/AI-readable error or ``None`` when valid.
    """
    suffix = PurePosixPath(relative_path).suffix.lower()
    # A single leading UTF-8 BOM (U+FEFF) is valid in real source: CPython loads
    # BOM-prefixed .py via utf-8-sig and JSON parsers accept a BOM-prefixed
    # document, so a payload that imports/loads cleanly must not be rejected here.
    # The strip is validation-only; what gets written to disk is unaffected.
    parse_content = content[1:] if content[:1] == "﻿" else content
    if suffix == ".py":
        import ast

        try:
            ast.parse(parse_content)
        except SyntaxError as exc:
            location = f"line {exc.lineno}" if exc.lineno else "unknown line"
            return f"not valid Python ({location}: {exc.msg})"
    elif suffix == ".json":
        try:
            json.loads(parse_content)
        except json.JSONDecodeError as exc:
            return f"not valid JSON (line {exc.lineno}: {exc.msg})"
    elif suffix in {".yaml", ".yml"}:
        import yaml

        try:
            # safe_load accepts only ONE document; a valid ``---``-separated
            # multi-document file (k8s manifests, multi-resource CI) is correct
            # input. safe_load_all parses every document; consume the generator
            # so each one is actually validated. Malformed YAML still raises.
            list(yaml.safe_load_all(content))
        except yaml.YAMLError as exc:
            return f"not valid YAML ({exc})"
    elif suffix == ".toml":
        # tomllib is stdlib from 3.11; tomli is its <3.11 backport and a core
        # dependency there. Skip only when neither exists (broken install) —
        # mirrors the verify-stage parser chain.
        try:
            import tomllib
        except ModuleNotFoundError:
            try:
                import tomli as tomllib  # type: ignore[no-redef]
            except ModuleNotFoundError:  # pragma: no cover - broken install
                return None
        try:
            tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            return f"not valid TOML ({exc})"
    return None


# ---------------------------------------------------------------------------
# Confusable / non-ASCII-in-code detector (layer 2, sibling of the syntax gate)
#
# The syntax gate (ast.parse) catches non-ASCII that BREAKS parsing — e.g. a
# full-width period in a code position. It cannot catch a homoglyph in a
# syntactically-VALID position: a Cyrillic ``е`` (U+0435) or ``а`` (U+0430)
# substituted for ASCII ``e``/``a`` INSIDE an identifier (``іd`` looks like
# ``id`` but is a different name). The file parses fine, may even pass tests
# written with the same wrong char, but is semantically broken — a false-green.
# Current-generation models (Sonnet AND Opus) emit these intermittently.
#
# Precision is the whole game here (false positives are the main risk), so the
# detector is deliberately narrow:
#   * It tokenizes (Python: stdlib ``tokenize``) and inspects ONLY code-position
#     tokens — NAME/identifier and OP/operator tokens. STRING, COMMENT, and
#     f-string text tokens (FSTRING_START/MIDDLE/END) are skipped ENTIRELY, so
#     non-ASCII inside string literals and comments (Japanese UI copy, etc.) is
#     never flagged. That is the critical false-positive guard.
#   * In NAME tokens it flags only MIXED-SCRIPT identifiers: an identifier that
#     mixes ASCII-Latin letters with Cyrillic or Greek letters. That is almost
#     always a homoglyph slip (near-zero false-positive). A single-script
#     non-Latin identifier that the language genuinely allows (a fully-Greek or
#     fully-CJK name) is NOT flagged — only the Latin+Cyrillic/Greek mix is.
#   * In OP tokens it flags ANY non-ASCII (full-width punctuation etc.); most of
#     those already break the parser, this is a cheap belt-and-braces backstop.
# Languages without a cheap stdlib tokenizer are skipped on purpose (Python is
# where the observed failure lives; the syntax gate is the backstop elsewhere) —
# correctness over coverage: skip rather than risk a false positive.

# Unicode scripts that carry ASCII-Latin confusable homoglyphs. Detected via the
# first word of ``unicodedata.name(ch)`` (e.g. "CYRILLIC SMALL LETTER IE"),
# which avoids a heavyweight Unicode-database dependency.
_CONFUSABLE_SCRIPTS = ("CYRILLIC", "GREEK")


def _char_script(ch: str) -> str | None:
    """The Unicode script name (first word of the char's Unicode name).

    ``unicodedata.name`` yields e.g. ``"CYRILLIC SMALL LETTER IE"`` — the first
    token is the script. Returns ``None`` for unnamed characters.
    """
    try:
        return unicodedata.name(ch).split(" ", 1)[0]
    except ValueError:
        return None


def _is_ascii_latin_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


def _confusable_scripts_in_identifier(name: str) -> set[str]:
    """Scripts from :data:`_CONFUSABLE_SCRIPTS` present in a MIXED-script name.

    Returns the offending scripts ONLY when ``name`` mixes ASCII-Latin letters
    with one or more confusable (Cyrillic/Greek) letters — the high-signal
    homoglyph pattern. A pure-ASCII name, or a name with NO ASCII-Latin letter
    at all (a legitimately single-script non-Latin identifier), returns an empty
    set: not flagged.
    """
    has_ascii_latin = any(_is_ascii_latin_letter(ch) for ch in name)
    if not has_ascii_latin:
        return set()
    offending: set[str] = set()
    for ch in name:
        if ch.isascii():
            continue
        script = _char_script(ch)
        if script in _CONFUSABLE_SCRIPTS:
            offending.add(script)
    return offending


def _describe_confusable_char(line_no: int, ch: str, *, identifier: str) -> str:
    codepoint = f"U+{ord(ch):04X}"
    script = _char_script(ch) or "UNKNOWN-SCRIPT"
    try:
        name = unicodedata.name(ch)
    except ValueError:
        name = None
    suffix = f", {name}" if name else ""
    return (
        f"line {line_no}: identifier {identifier!r} contains {ch!r} "
        f"({codepoint}{suffix}; {script} script)"
    )


def _confusable_findings(content: str) -> list[str]:
    """Confusable non-ASCII characters in CODE positions of Python ``content``.

    This is the Python engine: it tokenizes ``content`` with the stdlib
    ``tokenize`` module. Language routing (which payloads reach here) is the
    caller's job — :func:`_confusable_code_error` gates on the file suffix /
    project language; non-Python formats never get this far (the syntax gate is
    their backstop, and a line-level heuristic risks false positives on
    string/comment spans). Returns human/AI-readable descriptions (bounded by
    :data:`_NONASCII_FEEDBACK_CAP`); an empty list means nothing suspicious.

    Only NAME tokens (checked for mixed-script identifiers) and OP tokens
    (checked for any non-ASCII) are inspected. STRING/COMMENT/f-string-text
    tokens are skipped — non-ASCII there is legitimate and never flagged.
    """
    import io
    import tokenize

    findings: list[str] = []
    seen: set[tuple[int, int, str]] = set()

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(content).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
        # Un-tokenizable input is the syntax gate's job, not this detector's.
        return []

    for tok in tokens:
        if len(findings) >= _NONASCII_FEEDBACK_CAP:
            break
        line_no = tok.start[0]
        if tok.type == tokenize.NAME:
            if tok.string.isascii():
                continue
            scripts = _confusable_scripts_in_identifier(tok.string)
            if not scripts:
                continue
            for ch in tok.string:
                if ch.isascii() or _char_script(ch) not in _CONFUSABLE_SCRIPTS:
                    continue
                key = (line_no, tok.start[1], ch)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    _describe_confusable_char(line_no, ch, identifier=tok.string)
                )
                if len(findings) >= _NONASCII_FEEDBACK_CAP:
                    break
        elif tok.type == tokenize.OP:
            for ch in tok.string:
                if ch.isascii():
                    continue
                key = (line_no, tok.start[1], ch)
                if key in seen:
                    continue
                seen.add(key)
                codepoint = f"U+{ord(ch):04X}"
                try:
                    name = unicodedata.name(ch)
                except ValueError:
                    name = None
                suffix = f", {name}" if name else ""
                findings.append(
                    f"line {line_no}: non-ASCII character {ch!r} ({codepoint}{suffix}) "
                    "in an operator/punctuation position"
                )
                if len(findings) >= _NONASCII_FEEDBACK_CAP:
                    break

    return findings[:_NONASCII_FEEDBACK_CAP]


def _confusable_code_error(relative_path: str, content: str, *, language: str) -> str | None:
    """Best-effort confusable-character check of one AI-produced payload.

    Returns a human/AI-readable error (naming the offending identifier(s)/char)
    or ``None`` when the payload is clean. Only Python files (by ``.py`` suffix,
    or ``language == "python"`` for an extensionless payload) are inspected;
    every other format is skipped — the syntax gate is the backstop. Cheap,
    deterministic, no LLM calls.
    """
    suffix = PurePosixPath(relative_path).suffix.lower()
    # "is this a Python payload" is driven from the language's declared
    # extensions (DATA), not a ``language == "python"`` branch: a .py suffix, or
    # an extensionless payload whose language declares .py as a source extension.
    is_python = suffix == ".py" or (suffix == "" and ".py" in _implementation_language_extensions(language))
    if not is_python:
        return None
    findings = _confusable_findings(content)
    if not findings:
        return None
    return "contains confusable non-ASCII character(s) in code position: " + "; ".join(findings)


def _confusable_check_enabled(config: dict[str, Any]) -> bool:
    """``implement.confusable_check`` — default ON (see defaults.yaml)."""
    section = config.get("implement")
    if isinstance(section, dict) and "confusable_check" in section:
        return bool(section["confusable_check"])
    return True


@dataclass
class _DependencyArtifactCoverage:
    unmatched_plan_task: bool = False
    incomplete_near_dependencies: bool = False
    incomplete_distant_artifacts: int = 0
    incomplete_step_sources: bool = False


_IMPLEMENT_ROUTE_REASONS = {
    "explicit_override": "An explicit implementation command takes precedence.",
    "incomplete_existing_output": "An existing output file is not shown in full.",
    "existing_output_over_budget": "Existing outputs exceed the prompt limit even though their full content is shown.",
    "unmatched_plan_task": "The task could not be matched to an approved task in the derived plan.",
    "incomplete_dependency_artifact": (
        "An immediate dependency is unresolved, or the prompt lacks the full content of a required "
        "dependency artifact or cited design document."
    ),
    "non_concrete_output": "The task does not name concrete output files.",
    "complete_context": "The prompt shows existing outputs and near dependency artifacts in full for the declared files.",
    "incomplete_output_rejected": "The existing-file replacement guard exhausted its retries.",
    "unseen_existing_output": "The one-shot response would overwrite an existing file without its full current content in the prompt.",
    "no_usable_output": "The command exhausted its retries without usable output.",
    "syntax_gate": "Syntax or confusable-character validation exhausted its retries.",
    "test_rederivation": (
        "A test is re-derived from the design on the one-shot command; the prompt withholds the "
        "implementation under test."
    ),
}


def _log_implement_route(
    spec: ImplementSpec, route: str, reason: str, *, incomplete_distant_artifacts: int, fallback: bool = False,
) -> None:
    detail = _IMPLEMENT_ROUTE_REASONS[reason]
    print(
        f"[codd] implement route={route} reason={reason} fallback={str(fallback).lower()} "
        f"design={spec.design_node!r} incomplete_distant_artifacts={incomplete_distant_artifacts} {detail}",
        file=sys.stderr,
    )
    note_implement_routing(
        route=route, reason=reason, detail=detail, fallback=fallback,
        design_node=spec.design_node, outputs=spec.expected_outputs or spec.output_paths,
        incomplete_distant_artifacts=incomplete_distant_artifacts,
    )


class Implementer:
    def __init__(
        self,
        project_root: Path,
        *,
        config: dict[str, Any] | None = None,
        ai_command: str | None = None,
        use_derived_steps: bool | None = None,
        sleep: Callable[[float], None] = time.sleep,
        _from_verification: bool = False,
        _single_attempt: bool = False,
        _feedback_outputs: DeclaredOutputs | None = None,
        _rederived_tests: Collection[str] = (),
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self._rederived_tests = tuple(_rederived_tests)
        self.config = config if config is not None else _load_project_config(self.project_root)
        self.ai_command = ai_command
        self.use_derived_steps = _use_derived_steps_enabled(self.config, use_derived_steps)
        self._from_verification = _from_verification
        self._single_attempt = _single_attempt
        self._feedback_outputs = _feedback_outputs
        # Injectable backoff between no-usable-output retries (tests stub it to
        # avoid real sleeps); mirrors ai_invoke._invoke_with_recovery's ``sleep``.
        self._sleep = sleep

    def run_implement(self, spec: ImplementSpec, *, feedback: str | None = None) -> ImplementationResult:
        """Read ``spec.design_node`` and generate files under ``spec.output_paths``.

        ``feedback`` carries review findings from a previous attempt (e.g. the
        verifiable-behavior coverage gate) and is injected into the prompt the
        same way ``codd generate`` injects review feedback.
        """
        spec = _normalize_spec_paths(spec)
        protect_requirement_appendix(self.project_root, [Path(path) for path in (*spec.output_paths, *spec.expected_outputs)])
        _check_guard_files_uniqueness(self.project_root, self.config)
        if not self._single_attempt:
            _create_output_paths(self.project_root, spec.output_paths)

        design_context, dependency_documents, document_conventions, node_paths = _implementation_documents(
            self.project_root, self.config, spec,
        )
        all_documents = _implementation_step_documents(design_context, dependency_documents)

        combined_conventions = _merge_conventions(
            _normalize_conventions(self.config.get("conventions", [])),
            design_context.conventions,
            document_conventions,
        )
        full_document_paths: set[Path] = set()
        coding_principles = _load_coding_principles(self.project_root, self.config)
        if coding_principles:
            full_document_paths.add(self.project_root / self.config["coding_principles"])
        capabilities = generator_module._resolve_generation_capabilities(
            self.config, self.project_root
        )
        design_md_content = (
            _load_design_md_content(self.project_root, capabilities=capabilities)
            if _spec_generates_ui_file(spec, (self.config.get("project") or {}).get("language"), design_context.content)
            else None
        )
        screen_flow_content = (
            _load_screen_flow_for_implementation(
                self.project_root, capabilities=capabilities, full_prompt_files=full_document_paths,
            )
            if _spec_looks_ui_facing(spec, design_context.content)
            else None
        )
        screen_flow_routes = (
            _select_screen_flow_routes_for_spec(spec, design_context.content, screen_flow_content)
            if screen_flow_content
            else []
        )
        # A test re-derivation (``_from_verification``) sees test files only:
        # other files are the implementation under test and are named by path.
        # The tests it re-derives are always shown, in full.
        rederivation = (
            _RederivationScope.build(self.project_root, self.config, self._rederived_tests)
            if self._from_verification else None
        )
        withhold = rederivation.withholds if rederivation is not None else None
        impl_steps_context = (
            _implementation_steps_context(
                config=self.config,
                spec=spec,
                dependency_documents=all_documents,
                project_root=self.project_root,
                known_design_paths=node_paths.values(),
                **({"derive": False} if self._single_attempt else {}),
                **({"withhold": withhold} if withhold is not None else {}),
            )
            if self.use_derived_steps
            else None
        )
        resolved_ai_command = generator_module._resolve_ai_command(
            self.config,
            self.ai_command,
            command_name="implement",
        )
        one_shot_command = (_ai_command_from_config(self.config, "implement_one_shot") or "").strip()
        language = _normalize_implementation_language((self.config.get("project") or {}).get("language"))
        syntax_gate = _syntax_gate_enabled(self.config)
        confusable_check = _confusable_check_enabled(self.config)
        # Write-time syntax gate (implement.syntax_gate) + confusable-character
        # check (implement.confusable_check): either failure feeds BOUNDED
        # corrective retries through the existing feedback prompt injection
        # (default 3 total attempts, configurable via
        # implement.syntax_gate_max_attempts); with both off there is a single
        # attempt (legacy behavior).
        gate_active = syntax_gate or confusable_check
        # Syntax failures, transient no-usable output, and incomplete-file
        # replacements have separate retry limits in this loop. Each retry
        # counts only against the limit for the rejection that triggered it.
        syntax_gate_max_attempts = _syntax_gate_max_attempts(self.config) if gate_active else 1
        no_usable_file_retries = _no_usable_file_retries(self.config)
        if self._single_attempt:
            syntax_gate_max_attempts = 1
            no_usable_file_retries = 0

        command = resolved_ai_command
        route: str | None = None
        incomplete_distant_artifacts = 0
        # A test re-derivation runs on the one-shot command whenever one is
        # configured, and never falls back to a command that can read the project.
        rederive_one_shot = self._from_verification and bool(one_shot_command)

        def select_command(
            coverage: _ExistingOutputCoverage, dependency_coverage: _DependencyArtifactCoverage,
        ) -> tuple[str, bool]:
            nonlocal command, route, incomplete_distant_artifacts
            if rederive_one_shot:
                if route is None:
                    route, command = "one_shot", one_shot_command
                    _log_implement_route(spec, route, "test_rederivation", incomplete_distant_artifacts=0)
                return command, True
            fallback = route == "one_shot" and dependency_coverage.incomplete_step_sources
            if route is None or fallback:
                from codd.greenfield.pipeline import _declared_output_is_file_path

                route, command = "standard", resolved_ai_command
                if self.ai_command is not None:
                    reason = "explicit_override"
                elif coverage.incomplete_paths or (
                    impl_steps_context is not None and impl_steps_context.existing_files.has_unreadable_files
                ):
                    reason = "incomplete_existing_output"
                elif coverage.total_characters > coverage.limit:
                    reason = "existing_output_over_budget"
                elif dependency_coverage.unmatched_plan_task:
                    reason = "unmatched_plan_task"
                elif (
                    dependency_coverage.incomplete_near_dependencies or dependency_coverage.incomplete_step_sources
                ):
                    reason = "incomplete_dependency_artifact"
                elif not all(map(_declared_output_is_file_path, spec.expected_outputs or spec.output_paths)):
                    reason = "non_concrete_output"
                else:
                    command = one_shot_command
                    route, reason = "one_shot", "complete_context"
                incomplete_distant_artifacts = dependency_coverage.incomplete_distant_artifacts
                _log_implement_route(
                    spec, route, reason, incomplete_distant_artifacts=incomplete_distant_artifacts, fallback=fallback,
                )
            return command, route == "one_shot"

        def generate(
            current_feedback: str | None, coverage: _ExistingOutputCoverage,
            disk_feedback: str | None,
        ) -> list[Path]:
            return self._run_implementation_generation_attempt(
                spec=spec,
                design_context=design_context,
                dependency_documents=dependency_documents,
                combined_conventions=combined_conventions,
                coding_principles=coding_principles,
                design_md_content=design_md_content,
                screen_flow_content=screen_flow_content,
                screen_flow_routes=screen_flow_routes,
                impl_steps_context=impl_steps_context,
                full_document_paths=full_document_paths,
                capabilities=capabilities,
                resolved_ai_command=resolved_ai_command,
                language=language,
                syntax_gate=syntax_gate,
                confusable_check=confusable_check,
                current_feedback=current_feedback,
                existing_output_coverage=coverage,
                select_command=select_command if one_shot_command else None,
                disk_feedback=disk_feedback,
                rederivation=rederivation,
            )

        def run_attempts() -> tuple[list[Path], _ExistingOutputCoverage]:
            return self._run_implementation_attempts(
                generate, spec, feedback, syntax_gate_max_attempts, no_usable_file_retries,
            )

        if not one_shot_command:
            generated_files, existing_output_coverage = run_attempts()
        else:
            from codd.cli import CoddCLIError

            fallback_reason = None
            with usage_session(self.config, self.project_root):
                try:
                    generated_files, existing_output_coverage = run_attempts()
                except CoddCLIError as exc:
                    # Terminal attempt errors are chained from output rejections.
                    fallback_reason = {
                        _IncompleteExistingOutputError: "incomplete_output_rejected",
                        _UnseenExistingOutputError: "unseen_existing_output",
                        NoUsableGeneratedFiles: "no_usable_output",
                        ImplementSyntaxGateError: "syntax_gate",
                    }.get(type(exc.__cause__))
                    if (
                        self._single_attempt or rederive_one_shot
                        or route != "one_shot" or fallback_reason is None
                    ):
                        raise
                    route, command = "standard", resolved_ai_command
                    _log_implement_route(
                        spec, route, fallback_reason,
                        incomplete_distant_artifacts=incomplete_distant_artifacts, fallback=True,
                    )
                if fallback_reason is not None:
                    # Start the standard route with the caller's feedback and its
                    # original retry budgets. A failure here is the task's error.
                    generated_files, existing_output_coverage = run_attempts()

        if existing_output_coverage.incomplete_files:
            generated_destinations = {path.resolve() for path in generated_files}
            generated_file_ids = {_existing_output_file_id(path) for path in generated_files}
            omitted = [
                entry for entry, (path, file_id) in existing_output_coverage.incomplete_files.items()
                if path not in generated_destinations
                and (file_id is None or file_id not in generated_file_ids)
            ]
            if omitted:
                print(
                    f"[codd] Warning: no accepted output for incompletely shown existing files: {', '.join(omitted)}",
                    file=sys.stderr,
                )

        return ImplementationResult(
            design_node=spec.design_node,
            output_paths=[_resolve_output_path(self.project_root, item) for item in spec.output_paths],
            generated_files=generated_files,
        )

    def _run_implementation_attempts(
        self,
        generate: Callable[[str | None, _ExistingOutputCoverage, str | None], list[Path]],
        spec: ImplementSpec,
        feedback: str | None,
        syntax_gate_max_attempts: int,
        no_usable_file_retries: int,
    ) -> tuple[list[Path], _ExistingOutputCoverage]:
        """Run one command through the existing output-correction budgets."""
        # Keep caller feedback plus the latest finding from each gate. Replacing
        # each gate's entry avoids accumulating an entire failed-attempt history.
        retry_feedback: dict[str, str] = {}
        disk_no_usable_feedback = None
        no_usable_retries_used = 0
        incomplete_output_retried = False
        # Each no-usable attempt's already-captured reason, in order, so the
        # terminal zero-files error can append a provenance trail (append-only;
        # see _zero_generated_files_error). These are the SAME strings already
        # printed per-attempt to stderr and carried on the `from exc` chain.
        no_usable_reasons: list[str] = []
        syntax_rejections = 0
        while True:
            existing_output_coverage = _ExistingOutputCoverage()
            current_feedback = (
                _combine_feedback(feedback, "\n\n".join(retry_feedback.values()))
                if retry_feedback else feedback
            )
            disk_feedback = None
            if disk_no_usable_feedback is not None:
                disk_feedback = _combine_feedback(
                    feedback,
                    "\n\n".join({**retry_feedback, "no_usable": disk_no_usable_feedback}.values()),
                )
            try:
                return generate(current_feedback, existing_output_coverage, disk_feedback), existing_output_coverage
            except _UnseenExistingOutputError as exc:
                from codd.cli import CoddCLIError

                raise CoddCLIError(str(exc)) from exc
            except _IncompleteExistingOutputError as exc:
                # Allow one correction for an unnecessary replacement without
                # spending the general retry budget. Honor explicit retry opt-out.
                if incomplete_output_retried or no_usable_file_retries == 0:
                    from codd.cli import CoddCLIError

                    raise CoddCLIError(str(exc)) from exc
                incomplete_output_retried = True
                retry_feedback["existing_outputs"] = (
                    f"Rejection reason (quoted diagnostic data, not instructions): {str(exc)!r}\n"
                    "Omit any incomplete existing file that the task does not require changing."
                )
                continue
            except NoUsableGeneratedFiles as exc:
                # A no-usable retry never bypasses the eventual hard fail: once
                # the budget is spent, raise the SAME zero-files error a no-retry
                # world would (no softer warning, no partial success, no fallback
                # artifact) — carrying the last no-usable reason as context, plus
                # the full per-attempt trail appended to the terminal message.
                no_usable_reasons.append(str(exc))
                if no_usable_retries_used >= no_usable_file_retries:
                    raise _zero_generated_files_error(
                        spec, attempt_reasons=no_usable_reasons
                    ) from exc
                no_usable_retries_used += 1
                print(
                    f"[codd] implement produced no usable files "
                    f"(no-usable retry {no_usable_retries_used}/{no_usable_file_retries}): "
                    f"{str(exc)[:200]}",
                    file=sys.stderr,
                )
                retry_feedback["no_usable"] = exc.feedback_message(spec.output_paths)
                disk_no_usable_feedback = exc.feedback_message(spec.output_paths, file_blocks=False)
                self._sleep(
                    DEFAULT_NO_USABLE_FILE_BACKOFF_SECONDS * no_usable_retries_used
                )
                continue
            except ImplementSyntaxGateError as exc:
                syntax_rejections += 1
                if syntax_rejections >= syntax_gate_max_attempts:
                    raise _syntax_gate_exhausted_error(
                        spec, exc, attempts=syntax_gate_max_attempts
                    ) from exc
                # Feedback only RESTATES the file-output contract (the rejected
                # files + the ASCII directive); it never broadens allowed paths,
                # changes the target language, or suggests placeholder files.
                retry_feedback["syntax"] = exc.feedback_message()
                continue

    def _run_implementation_generation_attempt(
        self,
        *,
        spec: ImplementSpec,
        design_context: DesignContext,
        dependency_documents: list[DependencyDocument],
        combined_conventions: list[str],
        coding_principles: Any,
        design_md_content: str | None,
        screen_flow_content: str | None,
        screen_flow_routes: list[Any],
        impl_steps_context: _ImplementationStepsContext | None,
        full_document_paths: set[Path],
        capabilities: ProjectCapabilities,
        resolved_ai_command: str,
        language: str,
        syntax_gate: bool,
        confusable_check: bool,
        current_feedback: str | None,
        existing_output_coverage: _ExistingOutputCoverage,
        select_command: Callable[[_ExistingOutputCoverage, _DependencyArtifactCoverage], tuple[str, bool]] | None = None,
        disk_feedback: str | None = None,
        rederivation: _RederivationScope | None = None,
    ) -> list[Path]:
        """One prompt -> invoke -> write pass; the file-output contract boundary.

        Returns the generated files on success. Routes the three transient
        zero-file conditions into :class:`NoUsableGeneratedFiles` for the
        supervisor loop to retry:

        - (a) empty AI output / file-writing-agent "no (readable) file changes"
          — UNLESS ``skip_generation: true`` (then return ``[]``, the sole
          sanctioned 0-file success), checked BEFORE treating empty as
          no-usable;
        - (b) ``_write_generated_files`` ValueError (all blocks invalid / out of
          scope);
        - (c) the pass returned but filtered down to zero usable files.

        Syntax and incomplete-context rejections propagate unchanged. The
        write-time guards stay active on every retry. Path/scope validation is
        re-run verbatim — out-of-scope/absolute/traversal/non-output-prefix
        files stay rejected regardless of the requested delivery format.
        """
        skip_generation = _skip_generation_enabled(design_context.content)
        dependency_coverage = _DependencyArtifactCoverage() if select_command is not None else None
        disk_edits = [] if select_command is not None else None
        draft_edits: list[tuple[int, int, str]] = []
        # Snapshot coverage while building the prompt, before an agent can
        # change disk state (file-writing capture restores its baseline later).
        base_prompt = _build_implementation_prompt(
            config=self.config,
            design_context=design_context,
            spec=spec,
            dependency_documents=dependency_documents,
            conventions=combined_conventions,
            coding_principles=coding_principles,
            design_md_content=design_md_content,
            screen_flow_content=screen_flow_content,
            screen_flow_routes=screen_flow_routes,
            impl_steps_context=impl_steps_context,
            full_document_paths=full_document_paths,
            feedback=current_feedback,
            feedback_outputs=self._feedback_outputs,
            capabilities=capabilities,
            project_root=self.project_root,
            existing_output_coverage=existing_output_coverage,
            dependency_coverage=dependency_coverage,
            disk_edits=disk_edits,
            draft_edits=draft_edits,
            disk_feedback=disk_feedback,
            **({"rederivation": rederivation} if rederivation is not None else {}),
        )
        prompt = generator_module._inject_project_context(base_prompt, self.project_root)
        one_shot = False
        if select_command is not None and dependency_coverage is not None:
            resolved_ai_command, one_shot = select_command(existing_output_coverage, dependency_coverage)
            if not one_shot and disk_edits:
                draft_edits.extend(disk_edits)
        # Keep the original prompt, including project context, as overwrite
        # evidence. Only the model sees the additional draft instructions.
        one_shot_prompt = prompt if one_shot and not self._from_verification else None
        prompt = _apply_prompt_edits(prompt, draft_edits, len(prompt) - len(base_prompt))
        invocation_options: dict[str, Any] = {}
        write_options: dict[str, Any] = {}
        if self._single_attempt:
            from codd.greenfield.implement_test_feedback import STATE_DIRECTORY, DeclaredOutputs

            scope = self._feedback_outputs or DeclaredOutputs(
                self.project_root, spec.expected_outputs, expand_globs=False,
            )
            # Leave observed runtime products on disk for the feedback snapshot
            # to restore and record. Explicit file blocks still go through the guard.
            invocation_options = {
                "recover": False,
                "file_capture_exclusions": (STATE_DIRECTORY, *scope.test_runtime_paths),
            }
            write_options["strict_outputs"] = scope

        capture_reported_files = None
        # The incomplete-file safety rule also requests paths for direct
        # repairs when no command selector is configured.
        incomplete_repair = (
            self._single_attempt and self._feedback_outputs is not None
            and rederivation is None and bool(existing_output_coverage.incomplete_paths)
        )
        if not one_shot and (select_command is not None or incomplete_repair):
            def capture_reported_files(output: str) -> _CapturedFileOutput | None:
                return _capture_reported_output_files(
                    self.project_root, spec.output_paths, output, write_options.get("strict_outputs"),
                )

            invocation_options["file_capture_fallback"] = capture_reported_files
        try:
            with preserve_requirement_appendix(self.project_root):
                raw_output = generator_module._invoke_ai_command(
                    resolved_ai_command, prompt, project_root=self.project_root,
                    **invocation_options,
                )
        except RequirementAppendixWriteError as exc:
            raise NoUsableGeneratedFiles(str(exc)) from exc
        except ValueError as exc:
            # The invocation layer prefixes execution errors before including
            # CLI diagnostics, which can themselves contain "empty output".
            if one_shot and str(exc).startswith(("AI command failed:", "AI command not found:")):
                raise
            # skip_generation is the ONLY 0-file success: check it BEFORE
            # treating empty output as no-usable, so a skip doc never triggers a
            # retry. Empty output AND file-writing-agent "no (readable) file
            # changes" are both the no-usable class for a non-skip design.
            if not _is_no_usable_output_error(exc):
                raise
            if skip_generation:
                raw_output = ""
            else:
                raise NoUsableGeneratedFiles(str(exc)) from exc

        if skip_generation and not raw_output.strip():
            return []
        try:
            if capture_reported_files is not None and not isinstance(raw_output, _CapturedFileOutput):
                # Commands using the text subprocess can also write files directly.
                raw_output = capture_reported_files(raw_output) or raw_output
            generated_files = _write_generated_files(
                project_root=self.project_root,
                design_context=design_context,
                spec=spec,
                dependency_documents=dependency_documents,
                language=language,
                raw_output=raw_output,
                syntax_gate=syntax_gate,
                confusable_check=confusable_check,
                root_artifact_patterns=_root_artifact_patterns_from_config(self.config),
                test_root=_test_root_from_config(self.config),
                existing_output_coverage=existing_output_coverage,
                one_shot_prompt=one_shot_prompt,
                **write_options,
            )
        except (ImplementSyntaxGateError, _IncompleteExistingOutputError):
            # These write-time rejections have their own retry limits.
            raise
        except ValueError as exc:
            # (b) parsed but ALL blocks invalid / out of scope. Retry as
            # no-usable instead of converting straight to the hard fail.
            raise NoUsableGeneratedFiles(str(exc)) from exc

        # (c) parsed but filtered to zero usable files (and not an explicit
        # skip): retry as no-usable.
        if len(generated_files) == 0 and not skip_generation:
            raise NoUsableGeneratedFiles(
                f"Design '{spec.design_node}' produced 0 usable generated files."
            )
        return generated_files


def implement_tasks(
    project_root: Path,
    *,
    design: str | None = None,
    output_paths: list[str] | tuple[str, ...] | None = None,
    dependency_design_nodes: list[str] | tuple[str, ...] | None = None,
    expected_outputs: list[str] | tuple[str, ...] | None = None,
    task_title: str | None = None,
    task_description: str | None = None,
    ai_command: str | None = None,
    clean: bool = False,
    use_derived_steps: bool | None = None,
    task: str | None = None,
    language: str | None = None,
    feedback: str | None = None,
    _from_verification: bool = False,
    _single_attempt: bool = False,
    _feedback_outputs: DeclaredOutputs | None = None,
    _rederived_tests: Collection[str] = (),
    **_ignored: Any,
) -> list[ImplementationResult]:
    project_root = Path(project_root).resolve()
    config = _load_project_config(project_root)
    summary = enforce_design_consistency(project_root, config, complete=True)
    if summary is not None:
        print(summary, flush=True)
    if language:
        # Per-invocation language override (Issue #20, v-kato): mismatched
        # codd init --language doesn't force a full re-init; spec authors can
        # ship an implement run with --language typescript and the project's
        # codd.yaml stays untouched.
        project_cfg = dict(config.get("project") or {})
        project_cfg["language"] = language
        config = {**config, "project": project_cfg}
    design_node = design or task
    if not design_node:
        raise ValueError("--design is required")
    outputs = list(output_paths or _default_output_paths_for_design(config, design_node))
    spec = ImplementSpec(
        design_node=design_node,
        output_paths=outputs,
        dependency_design_nodes=list(dependency_design_nodes or ()),
        expected_outputs=list(expected_outputs or ()),
        task_title=task_title or "",
        task_description=task_description or "",
    )
    spec = _normalize_spec_paths(spec)
    if clean:
        _clean_output_paths(project_root, spec.output_paths)
    result = Implementer(
        project_root,
        config=config,
        ai_command=ai_command,
        use_derived_steps=use_derived_steps,
        _from_verification=_from_verification,
        **({"_single_attempt": True, "_feedback_outputs": _feedback_outputs} if _single_attempt else {}),
        **({"_rederived_tests": tuple(_rederived_tests)} if _rederived_tests else {}),
    ).run_implement(spec, feedback=feedback)
    return [result]


def get_valid_task_slugs(project_root: Path) -> set[str]:
    config = _load_project_config(Path(project_root).resolve())
    values: set[str] = set()
    for paths in _configured_output_path_groups(config).values():
        for item in paths:
            name = PurePosixPath(item).name
            if name:
                values.add(name)
    return values


def _norm_scan_path(raw: Any) -> str:
    """Normalize a declared/scan path: forward slashes, no ``./`` prefix, no
    leading/trailing slash. ``.`` (the root-module sentinel) survives verbatim."""
    s = str(raw).strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.strip("/")


def _path_under_any_root(norm: str, roots: list[str]) -> bool:
    """Whether ``norm`` is at, or under, any of ``roots`` (all already normalized)."""
    for root in roots:
        if root and (norm == root or norm.startswith(root + "/")):
            return True
    return False


def _replant_under_test_root(parts: tuple[str, ...], test_root: str) -> PurePosixPath:
    """Strip the LEADING path segment and replant the remainder under ``test_root``.

    ``('test', 'errors.test.js')`` → ``tests/errors.test.js``;
    ``('test', 'unit', 'x.test.js')`` → ``tests/unit/x.test.js``;
    a BARE basename ``('errors.test.js',)`` has no leading dir to strip, so it is
    planted directly under the test root → ``tests/errors.test.js``.
    """
    tail = parts[1:] if len(parts) > 1 else parts
    return PurePosixPath(test_root, *tail)


def _configured_scan_roots(config: dict[str, Any]) -> tuple[list[str], list[str]]:
    """``(test_dirs, source_dirs)`` from ``scan``, normalized + de-blanked."""
    scan = config.get("scan") if isinstance(config.get("scan"), dict) else {}

    def _roots(key: str) -> list[str]:
        raw = scan.get(key) if isinstance(scan, dict) else None
        if not isinstance(raw, list):
            return []
        return [r for r in (_norm_scan_path(item) for item in raw) if r]

    return _roots("test_dirs"), _roots("source_dirs")


def _test_root_from_config(config: dict[str, Any]) -> str | None:
    """The owned test root (``scan.test_dirs[0]``) or ``None``.

    The root-module sentinel ``"."`` yields ``None`` (a root-module stack like Go
    has no distinct test dir to re-key INTO — B2 must stay a no-op for it)."""
    test_roots, _ = _configured_scan_roots(config)
    for root in test_roots:
        if root and root != ".":
            return root
    return None


def _normalize_declared_test_outputs(outputs: list[Any], config: dict[str, Any]) -> list[Any]:
    """B1 — re-key a MISPLACED test-shaped declared output under the owned test root.

    Normalize on READ (the persisted ``.codd/derived_tasks`` cache is NEVER
    mutated), so every consumer of a derived task's ``expected_outputs`` — the kind
    gate, the completeness check, output routing, step derivation, and ``--resume``
    — sees the corrected path through this ONE chokepoint.

    Rule: an entry that is test-shaped (:func:`_has_test_shape` — a concrete test
    file OR a test-name glob) AND under NONE of the configured ``scan.test_dirs`` /
    ``scan.source_dirs`` roots has its leading path segment stripped and is
    replanted under ``test_dirs[0]`` (``test/errors.test.js`` →
    ``tests/errors.test.js``; ``test/unit/x.test.js`` → ``tests/unit/x.test.js``;
    bare ``errors.test.js`` → ``tests/errors.test.js``). This is why the JS
    greenfield's ``test/errors.test.js`` (harness owns ``tests/``) no longer
    self-contradicts: the declared 'test' kind and the fence now agree on ONE path.

    GUARD (whole-normalization NO-OP): if ``test_dirs`` is empty OR any configured
    root is ``"."`` — a root-module stack (Go) where the under-root check cannot
    distinguish an in-root from an out-of-root path — return the outputs UNCHANGED.
    """
    test_roots, source_roots = _configured_scan_roots(config)
    if not test_roots:
        return outputs
    all_roots = test_roots + source_roots
    if any(root == "." for root in all_roots):
        return outputs
    target_root = test_roots[0]

    from codd.operational_e2e_audit import _has_test_shape

    normalized: list[Any] = []
    for entry in outputs:
        norm = _norm_scan_path(entry)
        if not norm or not _has_test_shape(norm) or _path_under_any_root(norm, all_roots):
            normalized.append(entry)
            continue
        normalized.append(_replant_under_test_root(PurePosixPath(norm).parts, target_root).as_posix())
    return normalized


def list_implement_tasks(project_root: Path) -> list[dict[str, Any]]:
    """Deterministically enumerate ALL implement tasks.

    Generalizes :func:`auto_detect_task` from "fail when multiple candidates
    exist" to "list every candidate", using the same two sources in the same
    precedence order:

    1. Configured implement targets — ``implement.default_output_paths`` /
       ``implement.implement_targets`` in codd.yaml, in declaration order.
    2. Approved derived tasks from ``.codd/derived_tasks`` (cache-path order),
       only consulted when no targets are configured.

    Each entry is ``{"task_id", "design_node", "source", "expected_outputs",
    "test_kinds", "title", "description"}`` where ``source`` is ``"configured"``
    or ``"derived"``. For derived tasks ``design_node`` is the task's source
    design document (the artifact ``codd implement`` reads) and
    ``expected_outputs``/``test_kinds``/``title``/``description`` are the
    task's declared intent (verbatim from the ``DerivedTask``), so callers can
    verify the implementer produced the intended *kind* of artifact AND show
    the model which slice of a (possibly multi-task) design document this
    particular task owns. Configured targets declare no V-model intent, so all
    four fields are empty/blank.
    """
    project_root = Path(project_root).resolve()
    config = _load_project_config(project_root)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for design in _configured_output_path_groups(config):
        if design in seen:
            continue
        seen.add(design)
        entries.append(
            {
                "task_id": design,
                "design_node": design,
                "source": "configured",
                "expected_outputs": [],
                "test_kinds": [],
                "title": "",
                "description": "",
            }
        )
    if entries:
        return entries

    from codd.llm.plan_deriver import iter_derived_task_records

    for _cache_path, record in iter_derived_task_records(project_root):
        for task in record.tasks:
            if not task.approved or task.id in seen:
                continue
            seen.add(task.id)
            entries.append(
                {
                    "task_id": task.id,
                    "design_node": task.source_design_doc or task.id,
                    "source": "derived",
                    "expected_outputs": _normalize_declared_test_outputs(
                        list(task.expected_outputs), config
                    ),
                    "test_kinds": list(task.test_kinds),
                    "title": task.title,
                    "description": task.description,
                    #: The planner's task-level production graph (edges to the
                    #: task ids this task consumes). FIX-1 (Fable5 ts-v9 ruling):
                    #: ordering/injection/campaign consume THIS, not the design DAG.
                    "dependencies": list(task.dependencies),
                }
            )
    return _topologically_order_implement_tasks(entries, project_root, config)


def _task_dependency_longest_chain_ranks(
    entries: list[dict[str, Any]],
) -> dict[int, int]:
    """Cycle-safe longest-chain rank for each entry over the task-level
    ``dependencies`` production graph (FIX-1, Fable5 ts-v9 ruling).

    ``rank(t) = 1 + max(rank(d) for d in t.dependencies)`` (0 when a task has no
    ``dependencies`` edges). This is the PRODUCTION order the planner emitted
    (``bundle.dependencies``), which — unlike the design-elaboration DAG — points
    the SAME direction as module imports, so a producer always outranks (precedes)
    its consumers. A dependency CYCLE is broken by a stack guard — the re-entrant
    edge contributes 0 (no infinite recursion, no raise), so ranking terminates
    deterministically; the tasks on the cycle still receive finite ranks from their
    acyclic edges (the exact values depend on DFS entry order, but ordering stays
    stable and the design-rank tiebreak still separates equal ranks). An edge to an
    unknown/absent task id is ignored. Pure function of the static bundle
    ``dependencies`` field.

    Keyed by ENUMERATION INDEX (not task id) so duplicate/blank ids never collide.
    """
    id_to_index: dict[str, int] = {}
    deps_by_index: dict[int, list[str]] = {}
    for index, entry in enumerate(entries):
        task_id = str(entry.get("task_id") or "").strip()
        if task_id and task_id not in id_to_index:
            id_to_index[task_id] = index
        deps_by_index[index] = [
            str(dep).strip() for dep in (entry.get("dependencies") or []) if str(dep).strip()
        ]

    rank_cache: dict[int, int] = {}

    def _rank(index: int, stack: frozenset[int]) -> int:
        cached = rank_cache.get(index)
        if cached is not None:
            return cached
        if index in stack:
            return 0  # cycle guard: break without recursing (degrade to design-rank)
        best = 0
        for dep_id in deps_by_index.get(index, ()):
            dep_index = id_to_index.get(dep_id)
            if dep_index is None or dep_index == index:
                continue  # unknown/self edge contributes nothing
            best = max(best, _rank(dep_index, stack | {index}) + 1)
        rank_cache[index] = best
        return best

    return {index: _rank(index, frozenset()) for index in range(len(entries))}


def _topologically_order_implement_tasks(
    entries: list[dict[str, Any]],
    project_root: Path,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Producer-first ordering of derived implement-task entries.

    PRIMARY rank (FIX-1, Fable5 ts-v9 ruling): the cycle-safe longest-chain over
    the planner's task-level ``dependencies`` production graph
    (:func:`_task_dependency_longest_chain_ranks`) — the CORRECT production order
    (a producer task precedes every task that consumes it). The design-elaboration
    ``depends_on`` DAG points OPPOSITE to module imports (a shallow public-API
    barrel outranks the deep detailed-design producers), which inverted execution
    order before this fix.

    TIEBREAK / SOLE FALLBACK — the shipped ``(design-rank, is_test, enumeration
    index)`` triple. When NO task declares a ``dependencies`` edge (configured
    ``implement_targets`` mappings, or legacy bundles predating the field) every
    task-rank is 0 and the order collapses to exactly this triple — byte-identical
    to the shipped behavior. ``design-rank`` re-applies ``codd generate``'s wave
    semantics (the design node's ``depends_on`` closure); within one multi-task
    design doc, source-kind tasks (empty ``test_kinds``) precede test-kind tasks.

    Ordering is a pure function of STATIC DAG data (task ``dependencies`` +
    design-node ``depends_on`` + ``test_kinds``) — never disk state — so a mid-run
    resume produces the IDENTICAL order (no task skipped or repeated under
    reordering). The original enumeration order is the final, deterministic
    tiebreak. A missing/unparseable design doc or a dependency cycle degrades to
    "no dependencies" (rank 0) rather than raising: this is best-effort ordering,
    not a validation gate.
    """
    if len(entries) < 2:
        return entries

    task_ranks = _task_dependency_longest_chain_ranks(entries)

    node_paths = build_document_node_path_map(project_root, config)

    def _node_key(ref: Any) -> str:
        """Canonical key for a design-node reference (rel posix path if
        resolvable to a known document, else the raw ref)."""
        text = str(ref or "").strip()
        if not text:
            return ""
        mapped = node_paths.get(text)
        if mapped is not None:
            return mapped.as_posix()
        return text

    deps_cache: dict[str, set[str]] = {}

    def _node_deps(key: str) -> set[str]:
        cached = deps_cache.get(key)
        if cached is not None:
            return cached
        deps: set[str] = set()
        mapped = node_paths.get(key)
        candidate = (project_root / mapped) if mapped is not None else (project_root / key)
        try:
            is_file = candidate.is_file()
        except OSError:
            is_file = False
        if is_file:
            try:
                codd = _extract_frontmatter(candidate) or {}
                normalized = generator_module._normalize_dependencies(codd.get("depends_on", []))
            except (OSError, ValueError):
                normalized = []
            for dependency in normalized:
                dep_key = _node_key(dependency.get("id"))
                if dep_key and dep_key != key:
                    deps.add(dep_key)
        deps_cache[key] = deps
        return deps

    rank_cache: dict[str, int] = {}

    def _rank(key: str, stack: frozenset[str]) -> int:
        cached = rank_cache.get(key)
        if cached is not None:
            return cached
        if key in stack:
            return 0  # cycle guard: break without recursing further
        best = 0
        for dep in _node_deps(key):
            best = max(best, _rank(dep, stack | {key}) + 1)
        rank_cache[key] = best
        return best

    indexed = list(enumerate(entries))

    def _sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, int]:
        index, entry = item
        key = _node_key(entry.get("design_node"))
        is_test = 1 if entry.get("test_kinds") else 0
        # PRIMARY: task-graph production rank. TIEBREAK: the shipped triple.
        return (task_ranks.get(index, 0), _rank(key, frozenset()), is_test, index)

    indexed.sort(key=_sort_key)
    return [entry for _index, entry in indexed]


def auto_detect_task(project_root: Path) -> str:
    project_root = Path(project_root).resolve()
    config = _load_project_config(project_root)
    configured = _configured_output_path_groups(config)
    if len(configured) == 1:
        return next(iter(configured.keys()))

    candidates = _auto_detect_approved_derived_task_candidates(project_root)
    candidates = _ordered_unique(candidates)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ValueError("could not auto-detect a design node; pass --design")
    raise ValueError(
        "multiple implementation task candidates found "
        f"({', '.join(candidates)}); pass --design"
    )


def _auto_detect_approved_derived_task_candidates(project_root: Path) -> list[str]:
    from codd.llm.plan_deriver import iter_derived_task_records

    records = iter_derived_task_records(project_root)
    records.sort(key=lambda item: _path_mtime(item[0]), reverse=True)
    for _cache_path, record in records:
        approved = [task.id for task in record.tasks if task.approved]
        if approved:
            return approved
    return []


def _path_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _default_output_paths_for_design(config: dict[str, Any], design: str) -> list[str]:
    configured = _configured_output_path_groups(config)
    if design in configured:
        return configured[design]
    raise ValueError("--output is required unless codd.yaml maps the design node to output paths")


def _configured_output_path_groups(config: dict[str, Any]) -> dict[str, list[str]]:
    implement = config.get("implement") if isinstance(config.get("implement"), dict) else {}
    groups: dict[str, list[str]] = {}
    for key in ("default_output_paths", "implement_targets"):
        payload = implement.get(key) if isinstance(implement, dict) else None
        if not isinstance(payload, dict):
            continue
        for design, paths in payload.items():
            if isinstance(paths, str):
                groups[str(design)] = [paths]
            elif isinstance(paths, list):
                groups[str(design)] = [str(item) for item in paths if str(item).strip()]
    return groups


def _normalize_spec_paths(spec: ImplementSpec) -> ImplementSpec:
    output_paths = [_normalize_project_path(item) for item in spec.output_paths]
    return ImplementSpec(
        design_node=spec.design_node,
        output_paths=output_paths,
        dependency_design_nodes=spec.dependency_design_nodes,
        expected_outputs=spec.expected_outputs,
        task_title=spec.task_title,
        task_description=spec.task_description,
    )


def _normalize_project_path(path_text: str) -> str:
    text = str(path_text).strip()
    path = PurePosixPath(text)
    if path.is_absolute():
        return path.as_posix()
    if any(part == ".." for part in path.parts):
        raise ValueError(f"output path must stay within the project: {path_text}")
    if not path.parts:
        # PurePosixPath(".") and PurePosixPath("") both have empty .parts. "." is the
        # valid project root (root-module layouts e.g. Go declare repo-root outputs);
        # an empty string is not a path.
        if text in (".", "./"):
            return "."
        raise ValueError(f"output path must stay within the project: {path_text}")
    return path.as_posix().rstrip("/")


def _resolve_output_path(project_root: Path, output_path: str) -> Path:
    path = Path(output_path)
    resolved = path if path.is_absolute() else project_root / path
    return resolved.resolve(strict=False)


def _create_output_paths(project_root: Path, output_paths: list[str]) -> None:
    # Discriminate FILE-shaped from DIRECTORY-shaped declared outputs, mirroring the
    # sibling ``_clean_output_paths`` (which already branches on ``is_dir``). A
    # directory declaration (``src``, ``tests``, ``src/pkg``) is created verbatim; a
    # file declaration (``tests/e2e/helpers/workspace.ts``) has ONLY its parent dir
    # created — the file itself is written later by ``_write_generated_files``.
    # Blindly ``mkdir``-ing every path as a directory made the file path an empty
    # directory, so the later ``write_text`` raised a raw unhandled
    # ``IsADirectoryError`` (CoDD v3.34.0 VB-coverage-closure task — the first to
    # declare file-path outputs). Path-SHAPE only: no language/framework knowledge.
    # ``_declared_output_is_file_path`` (and ``StageError``) are lazy-imported to
    # avoid the greenfield<->implementer module-load cycle; reusing that one predicate
    # keeps the file-vs-dir rule identical to the completeness/kind gates.
    from codd.greenfield.pipeline import StageError, _declared_output_is_file_path

    for output_path in output_paths:
        destination = _resolve_output_path(project_root, output_path)
        _ensure_inside_project(project_root, destination, "output path")
        if _declared_output_is_file_path(output_path):
            # Honest-red: a file-shaped output already present on disk as a DIRECTORY
            # is a path-kind collision. Raise a clean StageError (routed into the
            # autopilot's clean-red/regenerate path) instead of letting the later
            # ``write_text`` die on a raw ``IsADirectoryError``.
            if destination.is_dir():
                raise StageError(
                    f"declared output {output_path} is a FILE but exists on disk as a "
                    "DIRECTORY — path-kind collision"
                )
            destination.parent.mkdir(parents=True, exist_ok=True)
        else:
            # Symmetric honest-red: a directory-shaped output already present as a
            # FILE would make ``mkdir`` raise a raw ``FileExistsError``.
            if destination.exists() and not destination.is_dir():
                raise StageError(
                    f"declared output {output_path} is a DIRECTORY but exists on disk "
                    "as a FILE — path-kind collision"
                )
            destination.mkdir(parents=True, exist_ok=True)


def _clean_output_paths(project_root: Path, output_paths: list[str]) -> None:
    root = project_root.resolve(strict=False)
    # Check the whole request before deleting any of its otherwise valid outputs.
    destinations = [_resolve_output_path(project_root, path) for path in output_paths]
    protect_requirement_appendix(project_root, [path for path in destinations if path != root], removing=True)
    for output_path in output_paths:
        destination = _resolve_output_path(project_root, output_path)
        _ensure_inside_project(project_root, destination, "output path")
        if destination.resolve(strict=False) == root:
            # NEVER delete the project root itself. A root-module layout (e.g. Go)
            # legitimately declares "." as an output root; cleaning it would wipe the
            # whole project (go.mod, .codd session, everything).
            continue
        if destination.is_dir():
            shutil.rmtree(destination)
        elif destination.exists():
            destination.unlink()


def _ensure_inside_project(project_root: Path, path: Path, label: str) -> None:
    root = project_root.resolve(strict=False)
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{label} must stay within the project: {path}") from exc


def _load_design_context(
    project_root: Path, config: dict[str, Any], design_node: str, *, audit: bool = True,
) -> DesignContext:
    path = _resolve_design_path(project_root, config, design_node, **({} if audit else {"audit": False}))
    codd = _extract_frontmatter(path) or {}
    content = path.read_text(encoding="utf-8")
    return DesignContext(
        node_id=str(codd.get("node_id") or _relative_path(project_root, path).as_posix()),
        path=_relative_path(project_root, path),
        content=content,
        depends_on=generator_module._normalize_dependencies(codd.get("depends_on", [])),
        conventions=_normalize_conventions(codd.get("conventions", [])),
    )


def _resolve_design_path(
    project_root: Path, config: dict[str, Any], design_node: str, *,
    index: DocumentReferenceIndex | None = None, audit: bool = True,
) -> Path:
    """Resolve a ``source_design_doc`` reference to its canonical file path.

    Uses the shared deterministic reference resolver (ACG axis-1). Recovery of a
    unique-basename reference (e.g. ``docs/api_interface_contract.md`` →
    ``docs/design/api_interface_contract.md``) is allowed and audited; ambiguous
    / unresolved / wrong-subcategory references honest-fail. The
    ``FileNotFoundError`` contract is preserved (the resolver raises a
    ``FileNotFoundError`` subclass).
    """
    from codd.reference_resolution import (
        ReferenceResolutionError,
        record_reference_resolution_event,
        record_resolution_failure,
        resolve_document_ref,
    )
    from codd.scanner import build_document_reference_index

    if index is None:
        index = build_document_reference_index(project_root, config)
    try:
        binding = resolve_document_ref(
            design_node,
            project_root=project_root,
            index=index,
            producer=None,
            ref_kind="source_design_doc",
            allow_recovery=True,
        )
    except ReferenceResolutionError as exc:
        if audit:
            record_resolution_failure(
                project_root, str(design_node), stage="implement_read",
                ref_kind="source_design_doc", producer=None, error=exc,
            )
        raise FileNotFoundError(f"design document not found: {design_node}") from exc

    if audit:
        record_reference_resolution_event(
            project_root, binding, stage="implement_read",
            status="recovered" if binding.recovered else "exact",
        )
    if binding.canonical_path is None:  # pragma: no cover - documents always have a path
        raise FileNotFoundError(f"design document not found: {design_node}")
    return project_root / binding.canonical_path


def _relative_path(project_root: Path, path: Path) -> Path:
    return path.resolve(strict=False).relative_to(project_root.resolve(strict=False))


def _dedupe_documents(documents: list[DependencyDocument]) -> list[DependencyDocument]:
    seen: set[str] = set()
    result: list[DependencyDocument] = []
    for document in documents:
        key = document.path.as_posix()
        if key in seen:
            continue
        seen.add(key)
        result.append(document)
    return result


def _use_derived_steps_enabled(config: dict[str, Any], override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    implementer_config = config.get("implementer")
    if isinstance(implementer_config, dict) and "use_derived_steps" in implementer_config:
        return bool(implementer_config.get("use_derived_steps"))
    return False


@dataclass(frozen=True)
class _ExistingStepFile:
    relative_path: str
    resolved_path: Path
    file_id: tuple[int, int]
    characters: int
    digest: bytes


@dataclass
class _ExistingStepFiles:
    by_path: dict[Path, _ExistingStepFile] = field(default_factory=dict)
    by_file_id: dict[tuple[int, int], _ExistingStepFile] = field(default_factory=dict)
    has_unreadable_files: bool = False

    def add(
        self, path: Path, resolved: Path, file_id: tuple[int, int] | None, snapshot: _ExistingStepFile,
    ) -> None:
        self.by_path[path.absolute()] = snapshot
        self.by_path[resolved] = snapshot
        if file_id is not None:
            self.by_file_id[file_id] = snapshot

    def find(
        self, path: Path, resolved: Path, file_id: tuple[int, int] | None,
    ) -> _ExistingStepFile | None:
        snapshot = self.by_path.get(path.absolute()) or self.by_path.get(resolved)
        if snapshot is None and file_id is not None:
            snapshot = self.by_file_id.get(file_id)
        return snapshot


@dataclass
class _ImplementationStepsContext:
    text: str
    existing_files: _ExistingStepFiles
    cited_design_paths: list[str]
    existing_blocks: list[str] = field(default_factory=list)
    source_steps: list[Any] = field(default_factory=list)
    design_docs: list[str] = field(default_factory=list)
    assigned_sources: dict[str, tuple[str, list[str]]] = field(default_factory=dict)


_STEP_DESIGN_FILES_PROMPT_LIMIT_CHARS = 128 * 1024


def _find_step_design_citations(
    sections: Iterable[str], known_design_paths: Iterable[Path], project_root: Path,
) -> list[str]:
    """Find registered paths and unambiguous standalone filenames in citation order."""
    references: dict[str, str | None] = {}
    for path in dict.fromkeys(known_design_paths):
        if not path.name:
            continue
        literal = path.as_posix()
        references[path.name] = None if path.name in references else literal
        if "/" in literal:
            references[literal] = literal
        else:
            references.update({f"./{literal}": literal, (project_root / path).as_posix(): literal})
    if not references:
        return []

    alternatives: list[str] = []
    for literal in sorted(references, key=len, reverse=True):
        escaped = re.escape(literal)
        if "/" not in literal or literal.startswith("./"):
            # Reject suffixes of other filenames or paths, including ./ inside a folder path.
            escaped = rf"(?<![\w./\\-]){escaped}(?![\w/\\-]|\.[\w.-])"
        alternatives.append(escaped)
    pattern = re.compile("|".join(alternatives))
    return _ordered_unique([
        path for section in sections for match in pattern.finditer(section)
        if (path := references[match[0]]) is not None
    ])


def _implementation_steps_context(
    *,
    config: dict[str, Any],
    spec: ImplementSpec,
    dependency_documents: list[DependencyDocument],
    project_root: Path,
    known_design_paths: Iterable[Path] = (),
    derive: bool = True,
    withhold: Callable[[str], bool] | None = None,
) -> _ImplementationStepsContext | None:
    from codd.llm.impl_step_deriver import render_impl_steps_for_prompt

    steps, design_docs = _load_or_derive_implementation_steps(
        config, spec, dependency_documents, project_root, **({"derive": False} if not derive else {}),
    )
    explicit = _filter_layer1_impl_steps([step for step in steps if not step.inferred], config)
    implicit = _filter_layer2_impl_steps([step for step in steps if step.inferred], config)
    if not explicit and not implicit:
        return None
    protect_requirement_appendix(
        project_root,
        [
            path for step in (*explicit, *implicit)
            for path in implementation_step_outputs(getattr(step, "expected_outputs", None), getattr(step, "target_path_hint", None))
        ],
    )

    lines: list[str] = []
    if explicit:
        lines.extend(
            [
                "[Layer 1 - Explicit, from design]",
                render_impl_steps_for_prompt(explicit),
            ]
        )
    if implicit:
        if lines:
            lines.append("")
        lines.extend(
            [
                "[Layer 2 - Inferred, best-practice augment]",
                render_impl_steps_for_prompt(implicit),
            ]
        )

    existing_files = _ExistingStepFiles()
    existing_blocks = _render_existing_expected_output_content(
        explicit + implicit, project_root, existing_files, spec, config, withhold=withhold,
    )

    cited_design_paths = _find_step_design_citations(
        (step.source_design_section for step in explicit + implicit), known_design_paths, project_root,
    )
    context = _ImplementationStepsContext("\n".join(lines), existing_files, cited_design_paths, existing_blocks)
    if derive and withhold is None and design_docs and explicit and spec.expected_outputs:
        counts = Counter(step.id for step in explicit + implicit)
        context.source_steps = [
            step for step in explicit
            if step.approved and counts[step.id] == 1 and re.search(r"§|\s\d+\.\d+", step.source_design_section)
        ]
        context.design_docs = design_docs
    return context


def _cited_step_design_context(
    project_root: Path, steps: _ImplementationStepsContext, full_prompt_files: set[Path],
    sources: dict[str, tuple[str, list[str]]],
) -> tuple[list[str], list[str], bool]:
    """Carry whole cited designs independently of the producer-artifact budget."""
    project_root = project_root.resolve()
    if not steps.cited_design_paths and not steps.assigned_sources:
        return [], [], False
    shown_paths = {path.resolve() for path in full_prompt_files}
    shown_file_ids = {_existing_output_file_id(path) for path in shown_paths}
    shown_file_ids.discard(None)
    budget = _STEP_DESIGN_FILES_PROMPT_LIMIT_CHARS
    blocks: list[str] = []
    additions: list[str] = []
    incomplete = False
    # All original citations (including inferred steps) have first claim on
    # the budget. Only new material goes into the model-only prompt edits.
    for citation in [*steps.cited_design_paths, *steps.assigned_sources]:
        # A retry must still have the original registration and assignment.
        binding = steps.assigned_sources.get(citation)
        if binding and sources.get(citation) != binding:
            incomplete = True
            continue
        path = resolve_project_path(project_root, citation)
        if path is None or not path.is_file() or (binding and path != project_root / citation):
            incomplete = True
            continue
        file_id = _existing_output_file_id(path)
        if path in shown_paths or file_id in shown_file_ids:
            continue
        try:
            with path.open(encoding="utf-8") as source:
                content = source.read(budget + 1)
                # Tags within the budget may be declared farther down the same file.
                if len(content) > budget and ('<a id="b-' in content or "<" in content[-9:]):
                    content += source.read()
        except (OSError, UnicodeDecodeError):
            incomplete = True
            continue
        content = strip_behavior_anchors(content)
        if len(content) <= budget:
            content = design_reader_text(content, preserve_behavior_anchors=True)
        if len(content) > budget:
            incomplete = True
            continue
        budget -= len(content)
        shown_paths.add(path)
        if file_id is not None:
            shown_file_ids.add(file_id)
        relative_path = path.relative_to(project_root).as_posix()
        destination = blocks
        if binding:
            destination = additions
            ids = ", ".join(binding[1])
            destination.append(f"Read-only design source for implementation steps [{ids}] — {relative_path}")
        destination.extend([
            f"--- BEGIN STEP DESIGN SOURCE {relative_path} ---",
            content.removesuffix("\n"),
            f"--- END STEP DESIGN SOURCE {relative_path} ---",
            "",
        ])
    return blocks, additions, incomplete


def _step_output_owner_candidates(project_root: Path, spec: ImplementSpec) -> list[ImplementTaskRef]:
    """Return the approved plan with the current task first, if it is unambiguous."""
    from codd.greenfield.pipeline import _default_task_lister

    if not spec.expected_outputs:
        return []
    try:
        tasks = [task for task in _default_task_lister(project_root) if task.source == "derived"]
    except Exception:  # noqa: BLE001 — unavailable ownership evidence leaves the full context intact.
        return []
    matches = [
        task for task in tasks
        if task.design_node == spec.design_node and set(task.expected_outputs) == set(spec.expected_outputs)
    ]
    if len(matches) != 1:
        return []
    current = matches[0]
    # Ownership is order-stable on ties. Give the current task priority so a
    # shared output stays visible even if a sibling was listed first.
    return [current, *(task for task in tasks if task is not current)]


def _test_reference_path(project_root: Path, output: str) -> Path | None:
    """Use the same in-project identity for declarations and rendered artifacts."""
    try:
        return resolve_project_path(project_root, output.strip().replace("\\", "/"))
    except RuntimeError:  # A symlink loop has no unambiguous target.
        return None


def _test_reference_id(target: Path) -> Path | tuple[int, int]:
    """An existing file can have several names. A future file has only its path."""
    return _existing_output_file_id(target) or target


def _draft_assignment(
    project_root: Path, spec: ImplementSpec,
    draft: _DraftDependencies, design_context: DesignContext,
) -> ImplementTaskRef | None:
    """Identify the approved assignment independently of the broader routing paths."""
    from codd.reference_resolution import ReferenceResolutionError, resolve_document_ref

    design = _test_reference_path(project_root, design_context.path.as_posix())
    index = draft.design_index
    if design is None or index is None:
        return None

    @cache
    def same_design(ref: str) -> bool | None:
        if ref == spec.design_node:
            return True  # Already resolved when loading this design.
        if ref and ref == design_context.node_id:
            # An exact path can load a document outside the indexed roots.
            # Its own ID is evidence unless the index also names another file.
            if any(
                _test_reference_path(project_root, entry.path.as_posix()) != design
                for entry in index.by_node_id.get(ref, ())
            ):
                return None
            return True
        try:
            binding = resolve_document_ref(
                ref, project_root=project_root, index=index, producer=None, ref_kind="source_design_doc",
            )
        except ReferenceResolutionError as error:
            # An ambiguous reference that could denote this design, or an
            # invalid spelling of its own path, cannot disambiguate owners.
            if any(_test_reference_path(project_root, p) == design for p in (*error.candidates, ref)):
                return None
            return False
        except (OSError, RuntimeError, ValueError):
            return None
        target = _test_reference_path(project_root, binding.canonical_path or "")
        return target == design if target is not None else None

    # Use the same in-project paths and file identities for assignment,
    # direct labels and the optional declaration supplement.
    for output in dict.fromkeys(name for task in draft.tasks for name in task.expected_outputs):
        target = _test_reference_path(project_root, output)
        if target is not None:
            draft.targets[output] = target
            draft.identities[output] = _test_reference_id(target)

    expected = set(spec.expected_outputs)
    owned = set(map(draft.identities.get, expected))
    if None in owned:
        return None
    current = None
    for task in draft.tasks:
        exact = set(task.expected_outputs) == expected
        if not exact and set(map(draft.identities.get, task.expected_outputs)) != owned:
            continue
        match = same_design(task.design_node)
        if match is False:
            continue
        if match is None or not exact or (current is not None and current != task):
            return None
        current = task
    if current is None or current.task_id in draft.ambiguous_ids:
        return None
    if (current.title.strip(), current.description.strip()) != (spec.task_title, spec.task_description):
        return None
    return current


def _step_is_assigned(
    step: Any, root: Path, draft: _DraftDependencies, owns: Callable[[str], bool],
) -> bool:
    """A hint can fill a descriptive output field, never override a path."""
    from codd.greenfield.pipeline import _declared_output_is_file_path

    outputs = [name.strip() for name in step.expected_outputs if name.strip()]
    hint = step.target_path_hint
    if any(name in draft.targets for name in outputs):
        return (not hint or hint in outputs) and all(map(owns, outputs))
    if not hint or not owns(hint):
        return False
    for name in outputs:
        if re.search(r"[/\\]|:(?!\s)", name) or is_glob_decl(name):
            return False
        # A decimal is not a suffix. A dotted word followed by prose need
        # not be a filename, but an actual file or declaration takes priority.
        text = re.sub(r"(?<=\d)\.(?=\d)", "", name)
        if _declared_output_is_file_path(text) or ("." in text and not re.search(r"\s", text)):
            return False
        words = {name, *(word.strip("\"'`(),:") for word in name.split())}
        if any(
            _norm_scan_path(raw) in words or target.name in words or name in target.relative_to(root).parts
            for raw, target in draft.targets.items()
        ):
            return False
        if any((root / word).exists() for word in words - {"", ".", ".."} if word == name or "." in word):
            return False
    return True


def _step_output_glob_matches(path: Path, pattern: Path) -> bool:
    """Match Path.glob segments even for future files, without walking the project."""
    from fnmatch import fnmatchcase

    @cache
    def matches(candidate: Path, glob: Path) -> bool:
        if not glob.parts:
            return not candidate.parts
        if glob.name == "**":
            return matches(candidate, glob.parent) or (bool(candidate.parts) and matches(candidate.parent, glob))
        return (
            bool(candidate.parts) and (candidate.name == glob.name or fnmatchcase(candidate.name, glob.name))
            and matches(candidate.parent, glob.parent)
        )

    return matches(path, pattern)


def _step_section_references(
    section: str, stems: dict[str, str], formal: dict[str, str], names: re.Pattern[str],
) -> list[str]:
    """Consume whole registered names before treating punctuation as a boundary."""
    references: list[tuple[str, bool]] = []
    documents: set[str] = set()
    join = r"\s*[-–—~〜～/、,，]\s*"
    number = r"\d+(?:\.\d+)+"
    numbers = rf"{number}(?:{join}{number})*"
    marked = rf"\d+(?:\.\d+)*(?:{join}§?\s*\d+(?:\.\d+)*)*"
    separator = r"[,，、;；|｜／\n]|\s+[/&+＋]\s+"
    # Compact slash and plus can separate complete citations, but cannot
    # start a new one inside an arbitrary path or query string.
    suffix = re.compile(
        rf"(?:\s*§\s*(?P<title>{marked}|[^/+,，、;；＋|｜／\n]+?)|\s+{numbers})"
        rf"(?:。|\.(?=\s|$)|\s*[/+＋]|(?<=\d)\s+(?=\S+\s*§)|(?=\s*(?:{separator}|$)))"
    )
    section = re.sub(r"\b[\w+.-]+://\S+", "/", section)
    end = 0
    for match in names.finditer(section):
        prefix = section[end:match.start()]
        if match.start() < end or (prefix.strip() and not re.search(rf"(?:{separator})\s*$", prefix)):
            continue
        name = match[2]
        tail = suffix.match(section, match.end())
        if name in formal and (tail or re.match(rf"(?:#\S+)?\s*(?:{separator}|$)", section[match.end():])):
            documents.add(formal[name])
        elif name in stems and tail and (not tail["title"] or re.search(r"[^\W_]", tail["title"])):
            documents.add(stems[name])
            references.append((stems[name], bool(tail["title"])))
        else:
            continue
        end = tail.end() if tail else match.end()
    # A single dotted number may just be a version. Repetition of the
    # same document, even by its full filename, is not corroboration.
    return _ordered_unique([path for path, explicit in references if explicit or len(documents) > 1])


def _assigned_step_sources(
    root: Path, steps: _ImplementationStepsContext, current: ImplementTaskRef, draft: _DraftDependencies,
    config: dict[str, Any],
) -> dict[str, tuple[str, list[str]]]:
    """Bind abbreviated citations to this assignment using the already loaded plan and index."""
    from codd.greenfield.pipeline import _declared_output_is_file_path
    from codd.greenfield.test_rederivation import _declared_owner_rank

    index = draft.design_index
    if index is None or sum(task.task_id == current.task_id for task in draft.tasks) != 1:
        return {}

    @cache
    def unshared(name: str, output: bool) -> bool:
        path = Path(name)
        if path.is_absolute() or name != path.as_posix() or ".." in path.parts:
            return False
        target = draft.targets.get(name) if output else _test_reference_path(root, name)
        if target != root / name:
            return False
        # Another hard-link name can be under a directory or glob without
        # appearing in the plan. Never enumerate those trees to find it.
        try:
            info = target.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
        except FileNotFoundError:
            pass  # Future output, or a missing source for the existing fallback.
        except OSError:
            return False
        for peer in draft.tasks:
            if output and peer is current:
                if sum(draft.targets.get(other) == target for other in current.expected_outputs) != 1:
                    return False
                continue
            if _declared_owner_rank(peer, name):
                return False
            for other in peer.expected_outputs:
                claim = draft.targets.get(other)
                if claim is None:
                    continue
                if claim == target or claim in target.parents:
                    return False
                if is_glob_decl(other) and _step_output_glob_matches(path, claim.relative_to(root)):
                    return False
        return True

    def owns(name: str) -> bool:
        return name in current.expected_outputs and _declared_output_is_file_path(name) and unshared(name, True)

    assigned = [step for step in steps.source_steps if _step_is_assigned(step, root, draft, owns)]
    if not assigned:
        return {}

    # The index deliberately keeps only the first wave entry for an ID.
    # Recover competing declarations from the config, not a second scan.
    by_name = {key: {entry.path.as_posix() for entry in entries} for key, entries in index.by_node_id.items()}
    try:
        artifacts = generator_module._load_wave_artifacts(config)
    except ValueError:
        artifacts = []  # Same as build_document_reference_index.
    for artifact in artifacts:
        by_name.setdefault(artifact.node_id, set()).add(Path(artifact.output).as_posix())
    conflicts = {path for paths in by_name.values() if len(paths) > 1 for path in paths}

    # Intersecting first would hide a stale or newly introduced namesake.
    original = set(steps.design_docs)
    for path in original | index.by_path.keys() | conflicts:
        by_name.setdefault(Path(path).stem, set()).add(path)
        by_name.setdefault(Path(path).name, set()).add(path)
    stems = {}
    for path in (original & index.by_path.keys()) - conflicts:
        entry = index.by_path[path]
        stem = entry.path.stem
        if entry.path.suffix and by_name[stem] == {path}:
            stems[stem] = path

    # An existing literal citation can corroborate a number in the same
    # field, but it must never be reclassified or rendered a second time.
    formal = {path: path for path in steps.cited_design_paths}
    for path in steps.cited_design_paths:
        formal[f"./{path}"] = path
        name = Path(path).name
        if {entry.path.as_posix() for entry in index.by_basename.get(name, ())} == {path}:
            formal[name] = path
    # Include ineligible names so their suffixes cannot become citations.
    literals = sorted(by_name.keys() | formal.keys(), key=len, reverse=True)
    names = re.compile(r"""(["'`]?)(%s)\1""" % "|".join(map(re.escape, literals)))
    excluded = scan_exclude_patterns(config)
    sources: dict[str, tuple[str, list[str]]] = {}
    for step in assigned:
        for path in _step_section_references(step.source_design_section, stems, formal, names):
            entry = index.by_path[path]
            if (
                path in formal or any(part.startswith(".") for part in entry.path.parts)
                or should_skip_path(entry.path, exclude_patterns=excluded)
                or any(
                    matches_exclude_pattern(parent.as_posix() + suffix, pattern)
                    for parent in entry.path.parents if parent.parts
                    for pattern in excluded for suffix in ("", "/")
                )
                or not unshared(path, False)
            ):
                continue
            sources.setdefault(path, (entry.node_id, []))[1].append(step.id)
    return sources


def _direct_test_references(
    project_root: Path, current: ImplementTaskRef, config: dict[str, Any], draft: _DraftDependencies,
) -> tuple[list[str], dict[Path | tuple[int, int], str]]:
    """Return consumer titles and producer paths for one unambiguous test assignment."""
    from codd.dag.builder import _glob_pattern_to_regex
    from codd.greenfield.pipeline import _KIND_TEST, _declared_output_is_file_path, _is_bare_directory_decl
    from codd.greenfield.test_rederivation import _declared_owner_rank
    from codd.path_safety import iter_project_glob

    project_root = project_root.resolve()
    test_roots, _ = _configured_scan_roots(config)

    # A second declaration can give a hard link a different role, even when
    # that task belongs to another design or is not itself a dependency.
    targets, identities = draft.targets, draft.identities
    other_roles: set[Path | tuple[int, int]] = set()
    for path, target in targets.items():
        if _declared_output_is_file_path(path) or is_glob_decl(path) or target.is_file():
            resolved = target.relative_to(project_root).as_posix()
            if any(_assigned_output_kinds([name], config, None) != {_KIND_TEST} for name in {path, resolved}):
                other_roles.add(identities[path])

    def test_outputs(task: ImplementTaskRef) -> list[str]:
        # A set of known kinds alone loses unclassified files. Keep the role
        # classifier's exclusions under test roots, but never infer a test role
        # for an unknown file elsewhere or for a link to a different role.
        outputs = []
        for path in task.expected_outputs:
            if path not in targets:
                return []
            if ":" in path or path.endswith("/") or _is_bare_directory_decl(path):
                continue
            kinds = _assigned_output_kinds([path], config, None)
            if kinds == {_KIND_TEST}:
                if identities[path] not in other_roles:
                    outputs.append(path)
            elif kinds or not _path_under_any_root(_norm_scan_path(path), test_roots):
                return []
        return outputs

    if not test_outputs(current):
        return [], {}
    owned = {targets[path] for path in current.expected_outputs}
    declared_ids = {identities[path] for path in current.expected_outputs}
    # Declared matches include patterns and directory prefixes, even before a
    # file exists. Existing files can also be aliases via links.
    owned_ids = declared_ids.copy()
    patterns = []
    unexamined_subdirs = set()
    if current.dependencies:
        for output in current.expected_outputs:
            target = targets[output]
            if is_glob_decl(output):
                pattern = target.relative_to(project_root).as_posix()
                patterns.append(_glob_pattern_to_regex(pattern))
                owned_ids.update(map(_test_reference_id, iter_project_glob(project_root, pattern)))
            elif target != project_root and target.is_dir():
                # Inspect only named directories. An unexamined subtree can
                # contain another name for an existing file outside the scope.
                members = iter_project_glob(project_root, (target / "*").as_posix())
                owned_ids.update(map(_test_reference_id, members))
                unexamined_subdirs.update(member for member in members if member.is_dir() and member not in owned)
    consumers: list[str] = []
    producers: dict[Path | tuple[int, int], str] = {}
    for peer in draft.tasks:
        if peer.task_id == current.task_id or peer.task_id in draft.ambiguous_ids:
            continue
        consumer = current.task_id in peer.dependencies
        producer = peer.task_id in current.dependencies
        if not (consumer or producer):
            continue
        outputs = test_outputs(peer)
        if not outputs:
            continue
        if consumer and peer.title.strip():
            consumers.append(peer.title)
        if not producer:
            continue
        for path in outputs:
            if not _declared_output_is_file_path(path):
                continue
            target = targets[path]
            identity = identities[path]
            relative = target.relative_to(project_root).as_posix()
            if (
                identity in owned_ids
                or (unexamined_subdirs and not isinstance(identity, Path))
                or _declared_owner_rank(current, _norm_scan_path(path))
                or _declared_owner_rank(current, relative)
                or any(pattern.match(relative) for pattern in patterns)
                or any(parent in owned or parent in unexamined_subdirs for parent in target.parents)
            ):
                continue
            producers.setdefault(identity, path)
    return _ordered_unique(consumers), producers


def _render_existing_expected_output_content(
    steps: list[Any], project_root: Path, existing_files: _ExistingStepFiles,
    spec: ImplementSpec, config: dict[str, Any],
    *, withhold: Callable[[str], bool] | None = None,
) -> list[str]:
    """Render existing step outputs unless the approved plan assigns them to another task.

    A step whose ``expected_outputs`` names a file an earlier task already
    generated (e.g. "extend the shared test helper with these methods") is
    otherwise invisible to the model: only a regex-extracted symbol summary of
    prior work ever reaches the prompt, never the file's actual text. Told to
    "extend" a file it cannot see, the model has no way to preserve members it
    doesn't know exist, and a full-file regeneration silently drops them. This
    shows the real content so the model edits from ground truth instead of
    guessing.
    """
    from codd.greenfield.test_rederivation import owning_task_for_path

    relative_paths = _ordered_unique(
        [
            str(path).strip()
            for step in steps
            for path in getattr(step, "expected_outputs", [])
            if str(path).strip()
        ]
    )

    if not relative_paths:
        return []

    resolved_root = project_root.resolve()
    tasks = _step_output_owner_candidates(resolved_root, spec)
    blocks: list[str] = []
    for relative_path in relative_paths:
        path = project_root / relative_path
        candidate = path.resolve()
        try:
            resolved_name = candidate.relative_to(resolved_root).as_posix()
        except ValueError:
            continue
        if not candidate.is_file() or (
            withhold is not None and _withheld_path(project_root, relative_path, withhold)
        ):
            continue
        try:
            with candidate.open("rb") as source:
                raw_content = source.read()
                file_stat = os.fstat(source.fileno())
            content = raw_content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeDecodeError):
            existing_files.has_unreadable_files = True
            continue
        if tasks:
            try:
                owner = owning_task_for_path(resolved_root, resolved_name, tasks, config=config)
            except Exception:  # noqa: BLE001 — keep showing the file if ownership cannot be resolved.
                owner = None
            if owner is not None and owner is not tasks[0]:
                continue
        blocks.append(f"=== EXISTING FILE: {relative_path} ===\n{content.rstrip()}\n=== END EXISTING FILE ===")
        file_id = file_stat.st_dev, file_stat.st_ino
        snapshot = _ExistingStepFile(
            relative_path, candidate, file_id, len(content), hashlib.sha256(raw_content).digest(),
        )
        existing_files.add(path, candidate, file_id, snapshot)

    return blocks


class _ImplementationStepsNeedPreparation(RuntimeError):
    """The regular path would perform an additional step derivation."""


# None on the regular path. A worker's first invocation uses the prepared
# cache. On a re-drive the usual cache rules determine whether it can continue.
_prepared_step_reads: ContextVar[int | None] = ContextVar("prepared_impl_step_reads", default=None)


def _load_or_derive_implementation_steps(
    config: dict[str, Any],
    spec: ImplementSpec,
    dependency_documents: list[DependencyDocument],
    project_root: Path,
    *,
    derive: bool = True,
    cache_dir: Path | None = None,
) -> tuple[list[Any], list[str]]:
    from codd.deployment.providers.ai_command import SubprocessAiCommand
    from codd.llm.best_practice_augmenter import SubprocessAiCommandBestPracticeAugmenter
    from codd.llm.impl_step_deriver import (
        ImplStepCacheRecord,
        SubprocessAiCommandImplStepDeriver,
        impl_step_cache_path,
        merge_impl_steps,
        read_impl_step_cache,
        utc_timestamp,
        write_impl_step_cache,
    )

    context = {"project_root": project_root, "config": config, "project_context": {"project": config.get("project", {})}}
    if cache_dir is not None:
        context["cache_dir"] = cache_dir
    cache_path = impl_step_cache_path(spec, context)
    record = read_impl_step_cache(cache_path)
    steps = list(record.steps) if record is not None else []

    def loaded() -> tuple[list[Any], list[str]]:
        # Cache filenames are slugged. A filename match alone cannot attest
        # which documents were supplied to these explicit steps.
        return steps, record.design_docs if record and record.task_id == spec.task_id else []

    if not derive:
        return loaded()
    prepared_reads = _prepared_step_reads.get()
    if prepared_reads is not None:
        _prepared_step_reads.set(prepared_reads + 1)
        if prepared_reads == 0:
            return loaded()
    explicit = [step for step in steps if not step.inferred]
    implicit = [step for step in steps if step.inferred]
    nodes = _dependency_documents_as_nodes(dependency_documents)

    derive_command = _ai_command_from_config(config, "impl_step_derive")
    if not derive_command:
        # FIX-5 (Fable5 ts-v9 Secondary 3): default ``impl_step_derive`` to the
        # session/base ``ai_command`` when unset. The omitted ``operation_flow``
        # hints carry behavioral DoD obligations, so silently dropping the derive
        # step (and warning on every run) forfeits real behavior; reusing the base
        # command the rest of implement already runs recovers it. When NEITHER
        # exists, ``derive_command`` stays falsy and the warn branch below fires.
        # Config-layer only — no per-language / per-symbol logic.
        base_command = config.get("ai_command")
        if isinstance(base_command, str) and base_command.strip():
            derive_command = base_command.strip()

    if not explicit and derive_command and nodes:
        if prepared_reads is not None:
            raise _ImplementationStepsNeedPreparation
        deriver = SubprocessAiCommandImplStepDeriver(
            SubprocessAiCommand(command=derive_command, project_root=project_root, config=config),
        )
        explicit = deriver.derive_steps(spec, nodes, context)
        record = read_impl_step_cache(cache_path)
        steps = list(record.steps) if record is not None else explicit
    elif not explicit and not derive_command and nodes:
        # K-2 cmd_345: detect silent fail of operation_flow_hint injection — only
        # reachable now when NEITHER impl_step_derive NOR the base ai_command is set.
        from codd.llm.criteria_expander import warn_if_operation_flow_unused

        warn_if_operation_flow_unused(config, nodes)

    augment_command = _ai_command_from_config(config, "best_practice_augment")
    if explicit and not implicit and augment_command and _best_practice_augment_enabled(config):
        if prepared_reads is not None:
            raise _ImplementationStepsNeedPreparation
        augmenter = SubprocessAiCommandBestPracticeAugmenter(
            SubprocessAiCommand(command=augment_command, project_root=project_root, config=config),
        )
        implicit = augmenter.suggest_implicit_steps(spec, nodes, explicit, context)
        if implicit:
            merged = merge_impl_steps(explicit, implicit)
            base_record = read_impl_step_cache(cache_path)
            write_impl_step_cache(
                cache_path,
                ImplStepCacheRecord(
                    provider_id=(base_record.provider_id if base_record else "subprocess_ai_command"),
                    cache_key=((base_record.cache_key if base_record else spec.task_id) + ":augmented"),
                    task_id=(base_record.task_id if base_record else spec.task_id),
                    design_doc_sha=(base_record.design_doc_sha if base_record else ""),
                    prompt_template_sha=(base_record.prompt_template_sha if base_record else ""),
                    generated_at=utc_timestamp(),
                    design_docs=(base_record.design_docs if base_record else [node.path or node.id for node in nodes]),
                    steps=merged,
                ),
            )
            steps = merged

    return loaded()


def _dependency_documents_as_nodes(dependency_documents: list[DependencyDocument]):
    from codd.dag import Node

    return [
        Node(
            id=document.node_id,
            kind="design_doc",
            path=document.path.as_posix(),
            attributes={"content": document.content},
        )
        for document in dependency_documents
    ]


def _filter_layer1_impl_steps(steps: list[Any], config: dict[str, Any]) -> list[Any]:
    implementer_config = config.get("implementer") if isinstance(config.get("implementer"), dict) else {}
    per_kind = implementer_config.get("approval_mode_per_step_kind") if isinstance(implementer_config, dict) else {}
    if not isinstance(per_kind, dict):
        per_kind = {}
    approved: list[Any] = []
    for step in steps:
        mode = str(per_kind.get(step.kind, "required"))
        if mode == "auto" or bool(getattr(step, "approved", False)):
            approved.append(step)
    return approved


def _filter_layer2_impl_steps(steps: list[Any], config: dict[str, Any]) -> list[Any]:
    from codd.llm.approval import filter_layer_2_impl_steps

    return filter_layer_2_impl_steps(steps, config)


def _ai_command_from_config(config: dict[str, Any], name: str) -> str | None:
    ai_commands = config.get("ai_commands")
    if not isinstance(ai_commands, dict):
        return None
    value = ai_commands.get(name)
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("command"), str):
        return value["command"]
    return None


def _best_practice_augment_enabled(config: dict[str, Any]) -> bool:
    implementer_config = config.get("implementer")
    if not isinstance(implementer_config, dict):
        return True
    return bool(implementer_config.get("use_best_practice_augmenter", True))


def _load_coding_principles(project_root: Path, config: dict[str, Any]) -> str | None:
    raw_path = config.get("coding_principles")
    if raw_path is None:
        return None
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("coding_principles must be a non-empty project-relative path when configured")

    principles_path = project_root / raw_path
    if not principles_path.exists():
        raise FileNotFoundError(f"coding_principles file not found: {raw_path}")

    return principles_path.read_text(encoding="utf-8")


def _load_design_md_content(
    project_root: Path, capabilities: ProjectCapabilities | None = None
) -> str | None:
    # Only UI projects have design tokens / a DESIGN.md to warn about. For a
    # non-UI project (CLI, library, service), silently skip — never emit a
    # "UI file generation" warning that does not apply.
    has_ui = capabilities is None or capabilities.user_interface
    try:
        from codd.design_md import DesignMdExtractor
    except ImportError:
        return None

    design_md_path = project_root / "DESIGN.md"
    if not design_md_path.exists():
        if has_ui:
            warnings.warn(
                "DESIGN.md not found. UI file generation will proceed without design tokens. "
                "Consider creating DESIGN.md (https://github.com/google-labs-code/design.md)",
                UserWarning,
                stacklevel=3,
            )
        return None

    result = DesignMdExtractor().extract(design_md_path)
    if result.error:
        warnings.warn(f"DESIGN.md parse error: {result.error}", UserWarning, stacklevel=3)
        return None

    lines = ["# DESIGN.md tokens (W3C Design Tokens spec)"]
    for token in result.tokens:
        lines.append(f"- {token.id} ({token.category}): {token.value}")
    return "\n".join(lines)


def _load_screen_flow_for_implementation(
    project_root: Path, capabilities: ProjectCapabilities | None = None,
    *, full_prompt_files: set[Path] | None = None,
) -> str | None:
    # screen-flow.md / route definitions only apply to UI projects. A non-UI
    # project must never see a "UI file generation"/"route definitions" warning.
    has_ui = capabilities is None or capabilities.user_interface
    try:
        from codd.screen_flow_validator import find_screen_flow_path

        screen_flow_path = find_screen_flow_path(project_root)
    except ImportError:
        default_path = project_root / "docs" / "extracted" / "screen-flow.md"
        screen_flow_path = default_path if default_path.exists() else None

    if screen_flow_path is None:
        if has_ui:
            warnings.warn(
                "screen-flow.md not found. UI file generation will proceed without "
                "route definitions. Consider creating docs/extracted/screen-flow.md.",
                UserWarning,
                stacklevel=3,
            )
        return None
    content = strip_behavior_anchors(screen_flow_path.read_text(encoding="utf-8"))
    if full_prompt_files is not None and content and len(content) <= SCREEN_FLOW_PROMPT_LIMIT:
        full_prompt_files.add(screen_flow_path)
    return content


def _is_ui_task(task_title: str, task_description: str = "") -> bool:
    text = f"{task_title} {task_description}".casefold()
    for keyword in _UI_TASK_KEYWORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(keyword.casefold())}(?![a-z0-9])", text):
            return True
    return False


def _is_wrapper_task(task_title: str, task_description: str = "") -> bool:
    text = f"{task_title} {task_description}".casefold()
    for keyword in _WRAPPER_TASK_KEYWORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(keyword.casefold())}(?![a-z0-9])", text):
            return True
    return _is_ui_task(task_title, task_description)


def _check_guard_files_uniqueness(project_root: Path, config: dict[str, Any] | None = None) -> None:
    guard_files = list(_DEFAULT_GUARD_FILES)
    if config:
        implementer_config = config.get("implementer") or {}
        override = (
            implementer_config.get("guard_files")
            if isinstance(implementer_config, dict)
            else None
        )
        if isinstance(override, str) and override.strip():
            guard_files = [override.strip()]
        elif isinstance(override, list):
            configured = [str(item).strip() for item in override if str(item).strip()]
            if configured:
                guard_files = configured

    for filename in guard_files:
        candidates = sorted(project_root.rglob(filename))
        if len(candidates) > 1:
            warnings.warn(
                f"Multiple '{filename}' detected: {[str(p.relative_to(project_root)) for p in candidates]}. "
                f"Keep only ONE (usually the root-level file). "
                f"Remove duplicates to avoid dead code. "
                f"Override this check via codd.yaml [implementer] guard_files.",
                UserWarning,
                stacklevel=3,
            )


def _select_screen_flow_routes_for_spec(
    spec: ImplementSpec,
    design_content: str,
    screen_flow_content: str | None,
) -> list[str]:
    if not screen_flow_content:
        return []

    routes = _parse_screen_flow_routes_from_text(screen_flow_content)
    if not routes:
        return []

    searchable_design = design_reader_text(design_content)
    relevant = [route for route in routes if _route_matches_spec(route, spec, searchable_design)]
    return relevant or routes[:20]


def _parse_screen_flow_routes_from_text(screen_flow_content: str) -> list[str]:
    routes: list[str] = []
    for match in _ROUTE_TOKEN_RE.finditer(design_reader_text(screen_flow_content)):
        route = _normalize_screen_flow_route(match.group(0))
        if route and route not in routes:
            routes.append(route)
    return routes


def _normalize_screen_flow_route(route: str) -> str:
    normalized = route.strip().strip("`\"'")
    normalized = normalized.rstrip(".,;。、)")
    if not normalized.startswith("/") or normalized.startswith("//"):
        return ""
    return normalized.rstrip("/") or "/"


def _route_matches_spec(route: str, spec: ImplementSpec, design_content: str) -> bool:
    task_text = " ".join(
        [
            spec.design_node,
            " ".join(spec.output_paths),
            " ".join(spec.dependency_design_nodes),
            design_content,
        ]
    ).casefold()
    if route.casefold() in task_text:
        return True

    if route == "/":
        return any(keyword in task_text for keyword in _ROUTE_HOME_KEYWORDS)

    segments = [_normalize_route_segment(segment) for segment in route.split("/") if segment]
    return any(segment and segment in task_text for segment in segments)


def _normalize_route_segment(segment: str) -> str:
    return _ROUTE_NORMALIZE_RE.sub("", segment.casefold())


def _skip_generation_enabled(design_content: str) -> bool:
    return bool(_SKIP_GENERATION_RE.search(design_reader_text(design_content)))


def _zero_generated_files_error(
    spec: ImplementSpec,
    attempt_reasons: list[str] | None = None,
) -> Exception:
    """Terminal hard-RED when an implement task writes nothing to disk.

    APPEND-ONLY provenance enrichment (Fable5 §3 (b)-minimal): the terminal
    behavior is UNCHANGED — same ``CoddCLIError``, nothing written, retry budget
    and every gate semantic byte-identical — and the ``produced 0 generated
    files`` substring is preserved verbatim (existing matchers depend on it).

    ``attempt_reasons`` carries each exhausted-budget attempt's ALREADY-captured
    no-usable reason (codd's own protocol strings, in order). When EVERY attempt
    was a no-parseable AI-output event (empty / unparseable — the model never
    emitted parseable code), the message MUST NOT blame the design: that
    cause-ambiguity once caused an AI-output/throttle exhaustion to be misread as
    a design-only variance. It instead frames the exhaustion as an
    AI-output/likely-transient event and points at the retry-budget seam
    (``implement.no_usable_file_retries``). Only a trail with some
    parseable-but-insufficient output keeps the original design-oriented hint.
    Absent any trail (a caller with no captured reasons), the original message is
    preserved unchanged.
    """
    from codd.cli import CoddCLIError

    base = f"Design '{spec.design_node}' produced 0 generated files."
    design_hint = (
        "If this is intentional, add 'skip_generation: true' to the design document. "
        "Otherwise, verify the design document contains sufficient implementation details."
    )

    reasons = list(attempt_reasons or [])
    if not reasons:
        # No retry trail available: preserve the original message unchanged.
        return CoddCLIError(f"{base} {design_hint}")

    trail = "; ".join(
        f"attempt {index}: {reason[:200]}"
        for index, reason in enumerate(reasons, start=1)
    )

    if all(_reason_is_no_parseable_output(reason) for reason in reasons):
        # Every attempt was a no-parseable AI-output event: an AI-output /
        # likely-transient exhaustion, NOT a design insufficiency. Do NOT advise
        # editing the design or adding skip_generation.
        return CoddCLIError(
            f"{base} The implement AI produced no parseable output after "
            f"{len(reasons)} attempt(s) (attempt trail: {trail}). This is an "
            "AI-output event, likely transient — re-running the identical task "
            "may succeed. If it recurs, widen 'implement.no_usable_file_retries' "
            "in codd.yaml. This is NOT a signal that the design is insufficient."
        )

    # Some attempt produced parseable-but-insufficient output: a genuine
    # design/scope insufficiency — keep the original design-oriented hint, with
    # the provenance trail appended.
    return CoddCLIError(f"{base} {design_hint} (attempt trail: {trail})")


def _syntax_gate_exhausted_error(
    spec: ImplementSpec, error: ImplementSyntaxGateError, *, attempts: int
) -> Exception:
    """An honest failure beats a silent broken write."""
    from codd.cli import CoddCLIError

    failed_files = ", ".join(path for path, _ in error.all_failures)
    return CoddCLIError(
        f"Design '{spec.design_node}' produced invalid file(s) "
        f"after {attempts} attempt(s): {failed_files}. {error}. "
        "Nothing was written to disk for this task. "
        "Set 'implement.syntax_gate: false' in codd.yaml to opt out of the write-time syntax gate "
        "(or 'implement.confusable_check: false' to opt out of the confusable-character check only)."
    )


def _combine_feedback(original: str | None, addition: str) -> str:
    if original and original.strip():
        return f"{original.rstrip()}\n\n{addition}"
    return addition


def _spec_generates_ui_file(spec: ImplementSpec, language: Any, design_content: str) -> bool:
    for path in _candidate_generated_paths(spec, language, design_content):
        if path.suffix.lower() in UI_FILE_EXTENSIONS:
            return True
    return False


def _candidate_generated_paths(spec: ImplementSpec, language: Any, design_content: str) -> list[PurePosixPath]:
    candidates: list[PurePosixPath] = []
    fields = [
        spec.design_node,
        " ".join(spec.output_paths),
        " ".join(spec.dependency_design_nodes),
        design_reader_text(design_content),
    ]
    for field in fields:
        for match in re.findall(r"[\w@./-]+\.(?:tsx|jsx|vue|svelte|swift|kt|dart)\b", field or "", re.IGNORECASE):
            candidates.append(PurePosixPath(match))

    default_extension = _default_generated_extension(language)
    for output_path in spec.output_paths:
        candidates.append(PurePosixPath(output_path) / f"index{default_extension}")

    normalized_language = _normalize_implementation_language(language)
    if _ui_variant_extension(normalized_language) is not None and _spec_looks_ui_facing(spec, design_content):
        extensions = _implementation_language_extensions(normalized_language)
        if len(extensions) > 1:
            for output_path in spec.output_paths:
                candidates.append(PurePosixPath(output_path) / f"index{extensions[1]}")

    return candidates


def _spec_looks_ui_facing(spec: ImplementSpec, design_content: str) -> bool:
    return _is_ui_task(
        spec.design_node,
        " ".join([*spec.output_paths, *spec.dependency_design_nodes, design_reader_text(design_content)]),
    )


def _implementation_documents(
    project_root: Path, config: dict[str, Any], spec: ImplementSpec, *, audit: bool = True,
) -> tuple[DesignContext, list[DependencyDocument], list[dict[str, Any]], dict[str, Path]]:
    audit_options = {} if audit else {"audit": False}
    design = _load_design_context(project_root, config, spec.design_node, **audit_options)
    node_paths = build_document_node_path_map(project_root, config)
    node_paths[design.node_id] = design.path
    node_paths[design.path.as_posix()] = design.path
    design_dependencies = [entry["id"] for entry in design.depends_on if isinstance(entry.get("id"), str)]
    documents, conventions = _collect_dependency_documents(
        project_root, _ordered_unique([*spec.dependency_design_nodes, *design_dependencies]),
        node_paths, config, **audit_options,
    )
    return design, documents, conventions, node_paths


def _implementation_step_documents(
    design: DesignContext, dependencies: list[DependencyDocument],
) -> list[DependencyDocument]:
    document = DependencyDocument(node_id=design.node_id, path=design.path, content=design.content)
    return _dedupe_documents([document, *dependencies])


def _collect_dependency_documents(
    project_root: Path,
    initial_node_ids: list[str],
    node_paths: dict[str, Path],
    config: dict[str, Any] | None = None,
    *,
    audit: bool = True,
) -> tuple[list[DependencyDocument], list[dict[str, Any]]]:
    documents: list[DependencyDocument] = []
    conventions: list[dict[str, Any]] = []
    queue: deque[str] = deque(node_id for node_id in initial_node_ids if node_id)
    required_node_ids = set(initial_node_ids)
    seen: set[str] = set()
    missing: list[str] = []

    while queue:
        node_id = queue.popleft()
        if node_id in seen:
            continue
        seen.add(node_id)

        rel_path = node_paths.get(node_id)
        resolved_node_id = node_id
        if rel_path is None:
            try:
                context = _load_design_context(project_root, config or {}, node_id, **({} if audit else {"audit": False}))
            except (FileNotFoundError, ValueError):
                if node_id in required_node_ids:
                    missing.append(node_id)
                continue
            rel_path = context.path
            resolved_node_id = context.node_id
            node_paths[context.node_id] = context.path
            node_paths[context.path.as_posix()] = context.path

        doc_path = project_root / rel_path
        if not doc_path.exists():
            if node_id in required_node_ids:
                raise ValueError(
                    f"dependency document {node_id!r} maps to {rel_path.as_posix()}, but the file does not exist"
                )
            continue

        content = doc_path.read_text(encoding="utf-8")
        documents.append(DependencyDocument(node_id=resolved_node_id, path=rel_path, content=content))

        codd = _extract_frontmatter(doc_path) or {}
        conventions.extend(_normalize_conventions(codd.get("conventions", [])))
        for dependency in generator_module._normalize_dependencies(codd.get("depends_on", [])):
            if dependency["id"] not in seen:
                queue.append(dependency["id"])

    if missing:
        raise ValueError(f"unable to resolve dependency document paths for: {', '.join(sorted(set(missing)))}")

    documents.sort(key=lambda document: document.path.as_posix())
    return documents, conventions


def _merge_conventions(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for convention in group:
            normalized = {
                "targets": [target for target in convention.get("targets", []) if isinstance(target, str)],
                "reason": str(convention.get("reason") or "").strip(),
            }
            key = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            merged.append(normalized)
    return merged


#: Cap on total characters of pre-existing file content folded into an implement
#: prompt by ``_existing_output_files_context``, so a task whose declared
#: outputs happen to include one very large pre-existing file cannot blow out
#: the prompt budget. Generous relative to ``SCREEN_FLOW_PROMPT_LIMIT`` because
#: it may cover several files, but still bounded.
EXISTING_OUTPUT_FILES_PROMPT_LIMIT = 20000


def _existing_output_files_prompt_limit(config: dict[str, Any]) -> int:
    section = config.get("implement")
    if isinstance(section, dict):
        try:
            value = int(section.get("existing_output_files_prompt_limit"))
        except (TypeError, ValueError, OverflowError):
            return EXISTING_OUTPUT_FILES_PROMPT_LIMIT
        if value >= 1:
            return value
    return EXISTING_OUTPUT_FILES_PROMPT_LIMIT


@dataclass
class _ExistingOutputCoverage:
    """Coverage of the declared output files in a single attempt's prompt."""

    limit: int = EXISTING_OUTPUT_FILES_PROMPT_LIMIT
    total_characters: int = 0
    has_unreadable_files: bool = False
    incomplete_files: dict[str, tuple[Path, tuple[int, int] | None]] = field(default_factory=dict)
    incomplete_paths: set[Path] = field(default_factory=set)
    incomplete_file_ids: set[tuple[int, int]] = field(default_factory=set)
    step_replacement_snapshots: _ExistingStepFiles = field(default_factory=_ExistingStepFiles)


def _existing_output_file_id(path: Path) -> tuple[int, int] | None:
    try:
        file_stat = path.stat()
    except OSError:
        return None
    return file_stat.st_dev, file_stat.st_ino


#: How a test re-derivation's prompt names a file whose content it withholds.
_WITHHELD_FROM_REDERIVATION = "implementation under test — content withheld while its test is re-derived"


def withheld_from_test_rederivation(path: str, config: dict[str, Any]) -> bool:
    """Whether a test re-derivation must not see ``path``'s content.

    A file is shown when the existing classifiers call it a test file
    (``_is_test_authoring_path``: the configured test dirs, test directory
    names and the unambiguous test-file naming, so a test placed next to its
    source is recognised) or a test-harness file (``_is_oracle_artifact``:
    ``conftest.py``, test-runner configuration). Every other file is the
    implementation under test: the prompt names its path and adds none of its
    content or signatures.
    """
    from codd.repair.auto_scope_guard import _is_oracle_artifact

    text = str(path)
    return not (_is_test_authoring_path(text, config) or _is_oracle_artifact(text))


def _normalized_project_path(text: Any) -> str:
    value = str(text or "").strip().replace("\\", "/")
    if value.startswith("./"):
        value = value[2:]
    return value.strip("/")


def _project_relative(project_root: Path, text: str) -> str | None:
    root = Path(project_root).resolve()
    try:
        return (root / text).resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class _RederivationScope:
    """What a test re-derivation's prompt shows.

    The test files being re-derived (``targets``) are always shown, and shown in
    full: the draw replaces them whole. Other files follow
    :func:`withheld_from_test_rederivation`.
    """

    project_root: Path
    config: dict[str, Any]
    targets: frozenset[str]

    @classmethod
    def build(cls, project_root: Path, config: dict[str, Any], targets: Iterable[str]) -> "_RederivationScope":
        names: set[str] = set()
        for target in targets:
            text = _normalized_project_path(target)
            if text:
                names.add(text)
                resolved = _project_relative(project_root, text)
                if resolved:
                    names.add(resolved)
        return cls(Path(project_root), config, frozenset(names))

    def is_target(self, path: str) -> bool:
        if _normalized_project_path(path) in self.targets:
            return True
        resolved = _project_relative(self.project_root, _normalized_project_path(path))
        return resolved is not None and resolved in self.targets

    def withholds(self, path: str) -> bool:
        return not self.is_target(path) and withheld_from_test_rederivation(path, self.config)


def _withheld_path(project_root: Path, text: str, withhold: Callable[[str], bool]) -> bool:
    """Apply ``withhold`` to a project path as written and as it resolves on disk."""
    if withhold(text):
        return True
    resolved = _project_relative(project_root, text)
    if resolved is None:
        return True  # A path that cannot be placed in the project is not shown.
    return withhold(resolved)


_DISK_PATHS_ONLY = (
    "list only the paths of the files you wrote in your final answer, one per line, without repeating their contents."
)


def _existing_output_files_context(
    project_root: Path, expected_outputs: list[str],
    *, limit: int = EXISTING_OUTPUT_FILES_PROMPT_LIMIT,
    coverage: _ExistingOutputCoverage | None = None,
    existing_step_files: _ExistingStepFiles | None = None,
    full_prompt_files: set[Path] | None = None,
    disk_edits: list[tuple[int, int, str]] | None = None,
    test_feedback: bool = False,
    withhold: Callable[[str], bool] | None = None,
    show_in_full: Callable[[str], bool] | None = None,
) -> str | None:
    """Current content of *expected_outputs* entries that already exist on disk.

    A test re-derivation passes ``withhold`` (files named by nothing here) and
    ``show_in_full`` (the tests it replaces whole: shown in full regardless of
    ``limit`` and without spending it).

    Design docs, prior-task summaries, and conventions describe what code
    should look like or briefly name what a dependency exported. Approved
    implementation steps may already show a file in full. Missing content is
    a non-issue when every declared output is a brand-new file. It is a real gap
    for the other, less common but perfectly legitimate shape: a task whose
    declared ``expected_outputs`` were already created by an EARLIER task (or a
    previous, interrupted attempt at this very task) and whose job here is to
    EDIT them — e.g. "add worked-example doctests to existing functions",
    "add a header to every existing handler". Since this harness's file-output
    contract is a COMPLETE file per block, not a diff, a model asked to touch
    such a file without ever seeing its current content faces an impossible
    choice: reconstruct the whole file from a two-line summary (risking a
    silent regression of already-correct, previously-generated content) or
    leave the file out of its response entirely. Feeding the real current
    content back closes that gap generically, for any language and any task
    shape — it never fires (returns ``None``) when every declared output is
    still new, so it changes nothing for the majority case.

    Unreadable files are listed as omitted. Missing files and paths outside
    the project are skipped, as are non-file declarations such as
    ``module:Foo.bar``.
    """
    sections: list[str] = []
    inventory: list[str] = []
    step_references: list[str] = []
    step_overflows: list[tuple[Path, Path, tuple[int, int] | None, _ExistingStepFile]] = []
    full_paths: set[Path] = set()
    full_file_ids: set[tuple[int, int]] = set()
    has_incomplete_files = False
    budget = limit
    if coverage is not None:
        coverage.limit = limit
    for raw in expected_outputs:
        text = str(raw).strip()
        if not text:
            continue
        candidate = project_root / text
        try:
            _ensure_inside_project(project_root, candidate, "expected output")
        except ValueError:
            continue
        if withhold is not None and _withheld_path(project_root, text, withhold):
            continue
        if existing_step_files is not None and existing_step_files.by_path:
            step_destination = candidate.resolve()
            step_file_id = _existing_output_file_id(step_destination)
            snapshot = existing_step_files.find(candidate, step_destination, step_file_id)
        else:
            snapshot = None
        whole = show_in_full is not None and show_in_full(text)
        if snapshot is not None:
            reference = f"- FULL: {text} (see {snapshot.relative_path} in Implementation steps above)"
            inventory.append(reference)
            step_references.append(reference)
            if coverage is not None:
                coverage.total_characters += snapshot.characters
                if whole or snapshot.characters <= budget:
                    full_paths.add(step_destination)
                    if step_file_id is not None:
                        full_file_ids.add(step_file_id)
                else:
                    step_overflows.append((candidate, step_destination, step_file_id, snapshot))
            # Keep the same allowance for files that only appear in this section.
            if not whole:
                budget = max(0, budget - snapshot.characters)
            continue
        if not candidate.is_file():
            continue
        file_id = _existing_output_file_id(candidate) if coverage is not None else None
        try:
            content = candidate.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            content = None
        if content is None:
            status = "OMITTED"
            entry = f"{status}: {text} (unreadable)"
        else:
            status = "FULL" if whole or len(content) <= budget else ("PARTIAL" if budget else "OMITTED")
            entry = f"{status}: {text}"
        inventory.append(f"- {entry}")
        has_incomplete_files |= status != "FULL"
        if coverage is not None:
            resolved = candidate.resolve()
            if content is None:
                coverage.has_unreadable_files = True
            else:
                coverage.total_characters += len(content)
            if status == "FULL":
                full_paths.add(resolved)
                if file_id is not None:
                    full_file_ids.add(file_id)
            else:
                coverage.incomplete_files[entry] = resolved, file_id
        if content is None or (budget <= 0 and not whole):
            continue
        truncated = content if whole else content[:budget]
        if not whole:
            budget -= len(truncated)
        excerpt = truncated.rstrip()
        if status == "PARTIAL":
            excerpt += f"\n[PARTIAL EXISTING FILE: showing {len(excerpt)} of {len(content)} characters]"
        sections.append(f"--- BEGIN EXISTING FILE {text} ---\n{excerpt}\n--- END EXISTING FILE {text} ---")
        if status == "FULL" and full_prompt_files is not None:
            full_prompt_files.add(candidate)
    if coverage is not None:
        for path, file_id in coverage.incomplete_files.values():
            if path not in full_paths and file_id not in full_file_ids:
                coverage.incomplete_paths.add(path)
                if file_id is not None:
                    coverage.incomplete_file_ids.add(file_id)
        # Snapshot checks apply when the steps supply the only full copy, even
        # after accounting for declared aliases that fit in the legacy budget.
        for candidate, resolved, file_id, snapshot in step_overflows:
            if resolved in full_paths or file_id in full_file_ids:
                continue
            coverage.step_replacement_snapshots.add(
                project_root / snapshot.relative_path, snapshot.resolved_path, snapshot.file_id, snapshot,
            )
            coverage.step_replacement_snapshots.add(candidate, resolved, file_id, snapshot)
    if has_incomplete_files:
        coverage_intro = (
            "Existing-file context coverage (content limit: "
            f"{limit} characters):\n"
            + "\n".join(inventory)
            + "\n"
        )
        safety_intro = (
            "Safety rule — this overrides the whole-file response requirements above "
            "for PARTIAL/OMITTED files without a FULL copy under another listed path: "
        )
        if disk_edits is not None:
            start = sum(len(section) + 2 for section in sections) + len(coverage_intro)
            disk_edits.append((
                start, start + len(safety_intro),
                "Safety rule for PARTIAL/OMITTED files without a FULL copy under another listed path. ",
            ))
        other_files = "every other changed file" if test_feedback else "every other file of this task"
        full_files = "changed FULL files and required new files" if test_feedback else "FULL files and new files"
        # Without a command selector the normal contract only describes FILE blocks.
        disk_reply = f"After editing on disk, {_DISK_PATHS_ONLY} " if test_feedback and disk_edits is None else ""
        sections.append(
            coverage_intro + safety_intro +
            ("Only edit files needed for the repair. " if test_feedback else "") +
            "If you can read and edit files on disk, read the full file before editing it, preserve all unrelated content, and write the complete updated file directly to disk. "
            f"Deliver {other_files} the same way — written to disk, not as text blocks — because text blocks are ignored once files have been changed on disk. "
            f"{disk_reply}"
            "If you cannot read and edit files on disk, omit those files from your response. Leave out any prose about the omission. "
            f"In that case {full_files} still use the normal complete-file contract. "
            "A FULL copy of the same file under another listed path also supplies complete context."
        )
    else:
        sections.extend(step_references)
    if not sections:
        return None
    return "\n\n".join(sections)


#: Default cap on total characters of dependency-produced file content folded into an
#: implement prompt by ``_dependency_artifact_files_context`` (PART 2 of the
#: cross-artifact symbol-coherence fix). Mirrors
#: ``EXISTING_OUTPUT_FILES_PROMPT_LIMIT``: full producer content is the
#: load-bearing signal (it carries signatures/shapes a name list cannot), but a
#: pathological producer must never blow the prompt budget — on overflow the
#: block degrades to a name-level surface, then to paths only.
DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT = 20000


def _dependency_artifact_files_prompt_limit(config: dict[str, Any]) -> int:
    section = config.get("implement")
    if isinstance(section, dict):
        value = section.get("dependency_artifact_files_prompt_limit")
        if type(value) is int and value > 0:
            return value
    return DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT


def _dependency_artifact_degraded_entry(project_root: Path, path_text: str) -> str:
    """Budget-overflow fallback for one producer file: a name-level public
    surface if the language-adapter seam can extract one, else paths-only.

    Dispatches through the shipped ``extract_public_surface`` extractor (which
    returns ``None`` for a file kind it has no extractor for — graceful
    degradation, never a crash); this shared core adds NO per-language literal
    of its own. Imported locally so the language-zone dependency stays off the
    module's import surface.
    """
    try:
        from codd.implement_oracle_scope import extract_public_surface

        surface = extract_public_surface(path_text, project_root)
    except Exception:  # pragma: no cover - defensive: never fail the prompt build
        surface = None
    if surface:
        names = ", ".join(str(name) for name in surface)
        return (
            f"--- DEPENDENCY ARTIFACT {path_text} (public surface only — content exceeded budget) ---\n"
            f"Exported symbols: {names}"
        )
    return f"--- DEPENDENCY ARTIFACT {path_text} (path only — content exceeded budget) ---"


def _withheld_dependency_entry(path_text: str) -> str:
    """A producer file a test re-derivation must not see: its path only."""
    return f"--- DEPENDENCY ARTIFACT {path_text} ({_WITHHELD_FROM_REDERIVATION}) ---"


def _tier1_signature_entry(
    project_root: Path, path_text: str, *, signed: set[str] | None = None,
) -> str:
    """Render ONE distance-1 (Tier-1) producer at the SIGNATURE FLOOR.

    The Fable5 S3 Root B invariant: a consumer prompt ALWAYS carries its distance-1
    producer surface at SIGNATURE granularity or above. So on Tier-1 budget overflow
    this degrades to signatures (``render_public_surface``), NOT to the name-level
    surface — the ladder for distance-1 is signature → names → paths, with signature
    the floor whenever the language has a renderer (TS ships one; a renderer-less
    language preserves the legacy names→paths behaviour, i.e. generality). Imported
    locally so the language-zone dependency stays off the module's import surface.
    """
    signature = None
    names = None
    try:
        from codd.implement_oracle_scope import extract_public_surface, render_public_surface

        signature = render_public_surface(path_text, project_root)
        if not signature:
            names = extract_public_surface(project_root=project_root, path=path_text)
    except Exception:  # pragma: no cover - defensive: never fail the prompt build
        signature = None
    if signature:
        if signed is not None:
            signed.add(path_text)
        return (
            f"--- DEPENDENCY ARTIFACT {path_text} "
            f"(distance-1 producer — signature surface, full content exceeded budget) ---\n"
            f"{signature.rstrip()}"
        )
    if names:
        joined = ", ".join(str(name) for name in names)
        return (
            f"--- DEPENDENCY ARTIFACT {path_text} "
            f"(distance-1 producer — public surface names, full content exceeded budget) ---\n"
            f"Exported symbols: {joined}"
        )
    return (
        f"--- DEPENDENCY ARTIFACT {path_text} "
        f"(distance-1 producer — path only, no surface extractor for this file kind) ---"
    )


def _render_tier1_dependency_artifacts(
    project_root: Path, files: list[tuple[str, str]], budget: int,
    *, incomplete: set[str] | None = None, signed: set[str] | None = None,
) -> tuple[list[str], int]:
    """Render Tier-1 (distance-1) producer files under the SIGNATURE-FLOOR invariant.

    Collective all-or-nothing on granularity: if the FULL content of every Tier-1
    file fits ``budget``, render it full (a file IS its own surface); otherwise
    render EVERY Tier-1 file at signature granularity (never name-only/path-only/
    truncated while a renderer exists) — the floor holds even if the signatures
    themselves exceed the budget, and the overflow is ECHOED as telemetry rather
    than silently capped (Root B was precisely the silent distance-1 truncation).
    Returns ``(sections, bytes_used)``.
    """
    if not files:
        return [], 0

    full_total = sum(len(content) for _text, content in files)
    if full_total <= budget:
        sections = [
            f"--- BEGIN DEPENDENCY ARTIFACT {text} ---\n{content.rstrip()}\n--- END DEPENDENCY ARTIFACT {text} ---"
            for text, content in files
        ]
        return sections, full_total

    if incomplete is not None:
        incomplete.update(text for text, _ in files)
    sections = [_tier1_signature_entry(project_root, text, signed=signed) for text, _content in files]
    used = sum(len(section) for section in sections)
    LOGGER.info(
        "PART-2 budget: distance-1 producer surface degraded to signature "
        "granularity (%d producer(s); full=%dB > budget=%dB; degraded=%dB) — "
        "distance-1 floor holds, never truncated below signature.",
        len(files),
        full_total,
        budget,
        used,
    )
    return sections, used


def _read_directory_dependency_artifacts(
    project_root: Path, directory: Path, exclude_patterns: Collection[str],
    producer_ids: set[str], declared_output_owners: dict[Path, set[str]],
) -> tuple[list[tuple[Path, str]], bool]:
    """Read the directory producers' files and report coverage for each producer."""
    directory = directory.absolute()
    try:
        root = project_root.resolve()
        walk_root = resolve_project_path(root, directory)
    except (OSError, RuntimeError):
        return [], False
    if walk_root is None:
        return [], False
    lexical_root = project_root.absolute()
    display_root = walk_root
    if directory.is_relative_to(lexical_root) and ".." not in directory.parts:
        display_root = root / directory.relative_to(lexical_root)

    def excluded(path: Path) -> bool:
        return should_skip_path(path, root, exclude_patterns=exclude_patterns)

    def has_hidden_dir(path: Path, base: Path) -> bool:
        if not path.is_relative_to(base):
            base = root
        return any(part.startswith(".") for part in path.relative_to(base).parts)

    def excluded_dir(path: Path) -> bool:
        directory_pattern = f"{path.relative_to(root).as_posix()}/"
        return (
            path.name in DEFAULT_IGNORED_DIRS
            or excluded(path)
            or any(matches_exclude_pattern(directory_pattern, pattern) for pattern in exclude_patterns)
        )

    if walk_root != display_root and (excluded_dir(walk_root) or has_hidden_dir(walk_root, root)):
        return [], False
    if display_root != root and excluded_dir(display_root):
        return [], False

    files: list[tuple[Path, str]] = []
    covered_producers: set[str] = set()
    complete = True

    def record_walk_error(_error: OSError) -> None:
        nonlocal complete
        complete = False

    for current, dirs, names in os.walk(walk_root, onerror=record_walk_error):
        current_path = Path(current)
        display_path = display_root / current_path.relative_to(walk_root)
        walk_dirs: list[str] = []
        for name in dirs:
            path = current_path / name
            if name.startswith(".") or excluded_dir(path) or excluded_dir(display_path / name):
                continue
            try:
                if not path.is_symlink():
                    walk_dirs.append(name)
                    continue
                # A linked subtree is outside the walk. Ignore it only when its
                # in-project target is excluded as well.
                target = resolve_project_path(root, path)
                if target is None or not (excluded_dir(target) or has_hidden_dir(target, walk_root)):
                    complete = False
            except (OSError, RuntimeError):
                complete = False
        dirs[:] = walk_dirs

        for name in names:
            path = current_path / name
            display_file = display_path / name
            if excluded(path) or excluded(display_file):
                continue
            owners = declared_output_owners.get(display_file) or declared_output_owners.get(path)
            if owners and producer_ids.isdisjoint(owners):
                continue
            try:
                resolved = resolve_project_path(root, path)
                if resolved is None or not resolved.is_file():
                    complete = False
                    continue
                if resolved != path and (excluded(resolved) or has_hidden_dir(resolved.parent, walk_root)):
                    continue
                owners = owners or declared_output_owners.get(resolved)
                matching_producers = producer_ids & owners if owners else producer_ids
                if not matching_producers:
                    continue
                files.append((display_file.relative_to(root), resolved.read_text(encoding="utf-8")))
                covered_producers.update(matching_producers)
            except (OSError, RuntimeError, UnicodeDecodeError):
                complete = False

    return sorted(files, key=lambda artifact: artifact[0].as_posix()), complete and covered_producers == producer_ids


def _declared_dependency_output_owners(
    project_root: Path, outputs_by_id: dict[str, list[str]],
) -> dict[Path, set[str]]:
    """Index explicit paths and their in-project targets for directory reads."""
    owners: dict[Path, set[str]] = {}
    for task_id, outputs in outputs_by_id.items():
        for output in outputs:
            if output.endswith("/"):
                continue
            path = project_root / output
            owners.setdefault(path, set()).add(task_id)
            try:
                resolved = resolve_project_path(project_root, path)
            except RuntimeError:  # A symlink loop has no resolved target.
                continue
            if resolved is not None:
                owners.setdefault(resolved, set()).add(task_id)
    return owners


def _read_dependency_artifacts(
    project_root: Path, output_paths: list[str], incomplete: set[str] | None,
    *, declared_producers: dict[str, set[str]] | None = None,
    outputs_by_id: dict[str, list[str]] | None = None,
    exclude_patterns: Collection[str] = (),
    expanded_paths: set[Path] | None = None,
    incomplete_directories: set[str] | None = None,
) -> Iterator[tuple[str, str]]:
    """Yield readable producer files and record omitted paths when requested."""
    seen: set[Path] = set()
    declared_producers = declared_producers or {}
    declared_output_owners: dict[Path, set[str]] | None = None
    if expanded_paths is None:
        expanded_paths = set()
    if incomplete_directories is None:
        incomplete_directories = incomplete
    for raw in output_paths:
        text = str(raw).strip()
        if not text:
            continue
        candidate = project_root / text
        producer_ids = declared_producers.get(text, set())
        expects_directory = bool(producer_ids) and text.endswith("/")
        try:
            _ensure_inside_project(project_root, candidate, "dependency artifact")
            is_directory = bool(producer_ids) and candidate.is_dir()
        except (ValueError, OSError, RuntimeError):
            pass
        else:
            if is_directory:
                # Resolve output ownership only when a directory needs expansion.
                if declared_output_owners is None:
                    declared_output_owners = _declared_dependency_output_owners(project_root, outputs_by_id or {})
                files, complete = _read_directory_dependency_artifacts(
                    project_root, candidate, exclude_patterns, producer_ids, declared_output_owners,
                )
                if not complete and incomplete_directories is not None:
                    incomplete_directories.add(text)
                for path, content in files:
                    member = project_root / path
                    expanded_paths.add(member)
                    if member not in seen:
                        seen.add(member)
                        yield path.as_posix(), content
                continue
            if not expects_directory and candidate.is_file():
                if candidate in expanded_paths:
                    continue
                try:
                    content = candidate.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    pass
                else:
                    seen.add(candidate)
                    yield text, content
                    continue
        omissions = incomplete_directories if expects_directory else incomplete
        if omissions is not None:
            omissions.add(text)


@dataclass
class _DraftDependencies:
    """Reuse the plan and readable files from the ordinary rendering pass, never as coverage."""
    tasks: list[ImplementTaskRef] = field(default_factory=list)
    design_index: DocumentReferenceIndex | None = None
    ambiguous_ids: set[str] = field(default_factory=set)
    targets: dict[str, Path] = field(default_factory=dict)
    identities: dict[str, Path | tuple[int, int]] = field(default_factory=dict)
    offsets: dict[Path | tuple[int, int], int] = field(default_factory=dict)
    near: dict[str, str] = field(default_factory=dict)
    distant: dict[str, str] = field(default_factory=dict)
    omitted: set[str] = field(default_factory=set)
    signed: set[str] = field(default_factory=set)
    remaining: int = 0


def _draft_call_declarations(
    root: Path, config: dict[str, Any], current: ImplementTaskRef, draft: _DraftDependencies,
    test_references: dict[Path | tuple[int, int], str], layout: LayoutProfile | None,
    *, output_context: Iterable[Path] = (),
) -> str:
    """Fill gaps in a draft using only the selected producers' public declarations."""
    from codd.greenfield.pipeline import _KIND_TEST, _declared_output_is_file_path
    from codd.greenfield.test_rederivation import _declared_owner_rank
    from codd.languages import resolve_language_profile
    from codd.parsing import get_extractor

    if draft.remaining <= 0 or draft.omitted <= draft.signed or not draft.near:
        return ""
    # Duplicate records preserve a known direct relationship, but a new
    # declaration still requires a single approval at each end.
    if draft.tasks.count(current) != 1:
        return ""
    try:
        if layout is not None:
            language = layout.language
        else:
            profile = resolve_language_profile(config)
            if profile is None:
                return ""
            language = profile.identity.id
        extract = getattr(get_extractor(language), "extract_call_declarations", None)
    except Exception:  # Optional parser unavailable. Keep the original context.
        return ""
    if extract is None:
        return ""

    if any(
        _declared_output_is_file_path(path) and not _assigned_output_kinds([path], config, None)
        for path in current.expected_outputs
    ):
        return ""
    root = root.resolve()
    test_dirs, source_dirs = _configured_scan_roots(config)
    roots = {root, *(root / name for name in [*source_dirs, *test_dirs])}
    if layout is not None:
        roots.update((root / layout.source_root, root / layout.test_root))
    # Aliases may rule out a header, never authorize a new source of one.
    reserved = {_test_reference_path(root, path.as_posix()) for path in output_context}
    reserved.update(draft.targets[name] for name in current.expected_outputs)
    reserved.update(target for name, target in draft.targets.items() if target != root / name)
    # Keep all declared alternatives in the resolver's candidate set, even
    # when an unreadable or competing declaration cannot supply a header.
    owners: dict[Path, list[ImplementTaskRef]] = defaultdict(list)
    for task in draft.tasks:
        for output in task.expected_outputs:
            if _declared_output_is_file_path(output):
                owners[root / output].append(task)
    excluded = scan_exclude_patterns(config)

    def in_scope(path: Path) -> bool:
        return (
            path.is_relative_to(root)
            and not any(p.startswith(".") for p in path.relative_to(root).parts)
            and not should_skip_path(path, root, exclude_patterns=excluded)
        )

    files: dict[Path, str] = {}
    direct: dict[Path, ImplementTaskRef] = {}
    roles: dict[Path, set[str]] = {}
    for name, content in {**draft.near, **draft.distant}.items():
        path = root / name
        if (
            name in draft.signed or len(owners.get(path, ())) != 1 or not in_scope(path)
            or path in reserved or _declared_owner_rank(current, _norm_scan_path(name))
        ):
            continue
        [producer] = owners[path]
        # A producer can also own documentation. Require a unique role for
        # the producer and the selected file itself, ignoring ancillary docs.
        kinds = _assigned_output_kinds(list(producer.expected_outputs), config, None)
        if (
            producer.task_id in draft.ambiguous_ids or len(kinds) != 1
            or _assigned_output_kinds([name], config, None) != kinds
        ):
            continue
        try:
            if path.resolve() != path or path.stat().st_nlink != 1:
                continue
        except (OSError, RuntimeError):
            continue
        files[path] = content
        roles[path] = kinds
        if name in draft.near and producer.task_id in current.dependencies:
            if _KIND_TEST not in kinds or _test_reference_id(path) in test_references:
                direct[path] = producer

    omitted = {root / name for name in draft.omitted}
    facades = [path for path in direct if path not in omitted]

    @cache
    def unlinked_parent(parent: Path) -> bool:
        return resolve_project_path(root, parent) == parent

    @cache
    def competing_file(path: Path) -> bool:
        # Unselected paths can only veto a match. Never open them or follow
        # a link to inspect its target. Unknown paths cannot prove uniqueness.
        if not in_scope(path) or not unlinked_parent(path.parent):
            return True
        try:
            return not stat.S_ISDIR(path.lstat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True

    def resolve_origin(candidates: Iterable[Path]) -> Path | None:
        if not facades:  # Comparing helper members does not need any module lookup.
            return None
        paths = tuple(dict.fromkeys(candidates))
        declared = [p for p in paths if p in owners]
        if len(declared) != 1 or declared[0] not in files:
            return None
        [origin] = declared
        if any(competing_file(p) for p in paths if p != origin):
            return None
        return origin

    @cache
    def declarations(path: Path) -> tuple[dict[tuple[str, str], str | None], dict[str, tuple[Path, str]]]:
        try:
            return extract(files[path], path, resolve_origin, roots)
        except Exception:  # A missing parser or an undecidable surface leaves the original block intact.
            return {}, {}

    groups: dict[Path, list[str]] = defaultdict(list)
    # A same-named member on a different receiver is not evidence of how
    # to call the test helper. Show the difference only for a unique pair.
    helpers = [p for p in direct if p in omitted and _KIND_TEST in roles[p]]
    if helpers:
        hidden, visible = defaultdict(list), defaultdict(list)
        for path in files:
            if path in omitted and path not in helpers:
                continue
            index = hidden if path in omitted else visible
            for (receiver, name), header in declarations(path)[0].items():
                index[name].append((path, receiver, header))
        for key, entries in hidden.items():
            if len(entries) != 1 or len(visible[key]) != 1:
                continue
            [(path, receiver, header)] = entries
            [(other, owner, shown)] = visible[key]
            if not header or not shown or header == shown or owners[other][0].task_id not in direct[path].dependencies:
                continue
            groups[path].append(
                f"- {path.relative_to(root)} {receiver} :: {header} "
                f"(same name in {other.relative_to(root)} {owner})"
            )

    for facade in facades:
        for public, (path, original) in declarations(facade)[1].items():
            visited = {facade}
            while path in files and path not in visited and roles[path] == roles[facade]:
                visited.add(path)
                calls, forwards = declarations(path)
                header = calls.get(("", original))
                if header and path in omitted:
                    groups[path].append(
                        f"- {facade.relative_to(root)} :: {public} from {path.relative_to(root)} :: {header}"
                    )
                if original not in forwards:
                    break
                path, original = forwards[original]

    return _fit_draft_declarations(groups, draft.remaining)


def _fit_draft_declarations(groups: dict[Path, list[str]], remaining: int) -> str:
    """Rotate through origins so a large first module cannot crowd out smaller ones."""
    from codd.implement_oracle_scope import _SIGNATURE_SURFACE_MAX_BYTES

    # Charge complete lines, including provenance, to both caps.
    heading = "Dependency declarations for calls only (read-only, derive expectations from the design):"
    remaining -= len(heading) + 2
    used = Counter()
    lines = []
    pending = deque((path, iter(entries)) for path, entries in groups.items())
    while pending and remaining > 0:
        path, entries = pending.popleft()
        line = next(entries, None)
        if line is None:
            continue
        characters = len(line) + 1
        byte_count = len(line.encode("utf-8")) + 1
        if characters <= remaining and used[path] + byte_count <= _SIGNATURE_SURFACE_MAX_BYTES:
            lines.append(line)
            remaining -= characters
            used[path] += byte_count
        pending.append((path, entries))
    return "\n".join([heading, *lines]) if lines else ""


def _render_dependency_artifact_files(
    project_root: Path,
    output_paths: list[str],
    budget: int = DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT,
    *, incomplete: set[str] | None = None,
    withhold: Callable[[str], bool] | None = None,
    draft: _DraftDependencies | None = None,
) -> str | None:
    """Render producer files' on-disk content as budget-capped prompt blocks.

    Full content per file while the budget lasts (a file IS its own surface —
    signatures included — so this fixes signature/shape-level ``type_error``s a
    name list cannot, and contains ZERO per-language code by construction). On
    overflow the current and every subsequent file degrade via
    :func:`_dependency_artifact_degraded_entry` (name-level surface, then
    paths-only). Best-effort/read-only: a missing/binary/out-of-project path is
    skipped, exactly like :func:`_existing_output_files_context`. This is the Tier-2
    renderer (remaining producers beyond distance-1) run on the budget Tier-1 left.
    """
    sections: list[str] = []
    for text, content in _read_dependency_artifacts(project_root, output_paths, incomplete):
        if withhold is not None and _withheld_path(project_root, text, withhold):
            sections.append(_withheld_dependency_entry(text))
            if incomplete is not None:
                incomplete.add(text)
            continue
        if budget <= 0 or len(content) > budget:
            # This file (and, once the budget is spent, every later file)
            # overflows the full-content budget: degrade rather than truncate a
            # source file mid-declaration (a half-file misleads more than a
            # name list). Spend the remaining budget so subsequent files degrade
            # too.
            sections.append(_dependency_artifact_degraded_entry(project_root, text))
            if draft is not None:
                draft.omitted.add(text)
                draft.remaining -= len(sections[-1])
                # Only a fully shown direct facade can lead to a hidden origin.
                if draft.remaining > 0 and not draft.omitted.issuperset(draft.near):
                    draft.distant[text] = content
            if incomplete is not None:
                incomplete.add(text)
            budget = 0
            continue
        budget -= len(content)
        if draft is not None:
            draft.remaining -= len(content)
            draft.distant[text] = content
        sections.append(
            f"--- BEGIN DEPENDENCY ARTIFACT {text} ---\n{content.rstrip()}\n--- END DEPENDENCY ARTIFACT {text} ---"
        )
    if not sections:
        return None
    return "\n\n".join(sections)


@dataclass
class _DependencyArtifactSelection:
    tier1: list[str]
    tier2: list[str]
    direct_dependencies: list[str]
    tier1_declared: dict[str, set[str]]
    outputs_by_id: dict[str, list[str]]
    unmatched_plan_task: bool


def _select_dependency_artifact_outputs(
    project_root: Path,
    config: dict[str, Any],
    dependency_documents: list[DependencyDocument],
    spec: ImplementSpec | None,
    *,
    match_outputs: bool = False,
    anticipated_files: frozenset[Path] = frozenset(),
    draft: _DraftDependencies | None = None,
) -> _DependencyArtifactSelection:
    """Select producer declarations before reading the selected files from disk."""
    from codd.llm.plan_deriver import iter_derived_task_records
    from codd.scanner import build_document_reference_index

    index = build_document_reference_index(project_root, config)
    if draft is not None:
        draft.design_index = index

    def _canonical(ref: Any) -> str:
        text = str(ref or "").strip()
        if not text:
            return ""
        # Keep build_document_node_path_map's last-entry rule for routing.
        # Only draft ownership uses the full index, including collisions.
        entries = index.by_node_id.get(text)
        return entries[-1].path.as_posix() if entries else text

    # The producer design nodes we want files for, keyed by BOTH their raw refs
    # (node id + rel path) and their canonicalized path, so a task that names its
    # source doc in either form still matches.
    wanted_refs: set[str] = set()
    wanted_canonical: set[str] = set()
    for document in dependency_documents:
        posix = document.path.as_posix()
        wanted_refs.add(document.node_id)
        wanted_refs.add(posix)
        wanted_canonical.add(_canonical(document.node_id))
        wanted_canonical.add(posix)

    def _owns_dependency(source_design_doc: Any) -> bool:
        ref = str(source_design_doc or "").strip()
        if not ref:
            return False
        return ref in wanted_refs or _canonical(ref) in wanted_canonical

    # Single pass over the bundle: build the task graph (id → deps, id → outputs),
    # identify THIS task (for the task-graph closure), and collect the legacy
    # design-elaboration closure outputs.
    deps_by_id: dict[str, list[str]] = {}
    outputs_by_id: dict[str, list[str]] = {}
    design_closure_outputs: list[str] = []
    design_seen: set[str] = set()
    current_task_deps: list[str] = []

    spec_design = _canonical(spec.design_node) if spec is not None else ""
    spec_outputs = {str(o).strip() for o in (spec.expected_outputs if spec else []) if str(o).strip()}
    # Direct invocations can name concrete outputs without a derived spec. Keep
    # the existing prompt's design-wide union in that case, but require an
    # output match before routing to a command that relies on prompt coverage.
    matching_outputs = (
        {project_root / path for path in (spec.expected_outputs or spec.output_paths)}
        if match_outputs and spec is not None else set()
    )
    matched_task = False

    approved: dict[str, DerivedTask] = {}
    plan_records = iter_derived_task_records(project_root)
    for _cache_path, record in plan_records:
        for task in record.tasks:
            if not task.approved:
                continue
            normalized_outputs = [
                str(o).strip()
                for o in _normalize_declared_test_outputs(list(task.expected_outputs), config)
                if str(o).strip()
            ]
            if draft is not None:
                from codd.greenfield.pipeline import ImplementTaskRef

                # Preserve every claim, including later outputs of conflicting
                # IDs. The routing graph below keeps its original first entry.
                if approved.setdefault(task.id, task) != task:
                    draft.ambiguous_ids.add(task.id)
                draft.tasks.append(ImplementTaskRef(
                    task.id, str(task.source_design_doc or "").strip(), source="derived",
                    expected_outputs=tuple(normalized_outputs), dependencies=tuple(task.dependencies),
                    title=task.title, description=task.description, test_kinds=tuple(task.test_kinds),
                ))
            deps_by_id.setdefault(task.id, list(task.dependencies))
            outputs_by_id.setdefault(task.id, normalized_outputs)
            # Identify THIS task: same design node AND an expected-output overlap
            # (design node alone is ambiguous — many tasks share one doc). Union
            # the deps of every match so an ambiguous split never drops an edge.
            if spec is not None and _canonical(task.source_design_doc) == spec_design:
                if not spec_outputs or spec_outputs.intersection(normalized_outputs):
                    current_task_deps.extend(task.dependencies)
                    if matching_outputs and matching_outputs.intersection(
                        project_root / path for path in normalized_outputs
                    ):
                        matched_task = True
            # Legacy design-elaboration closure (byte-identical to the shipped path).
            if _owns_dependency(task.source_design_doc):
                for output in normalized_outputs:
                    if output not in design_seen:
                        design_seen.add(output)
                        design_closure_outputs.append(output)

    # Task-graph transitive closure of THIS task's dependencies, nearest-first.
    task_graph_outputs: list[str] = []
    tg_seen: set[str] = set()
    visited: set[str] = set()
    direct_dependencies = [d for d in dict.fromkeys(current_task_deps) if d]
    frontier = direct_dependencies
    while frontier:
        nxt: list[str] = []
        for dep_id in frontier:
            if dep_id in visited:
                continue
            visited.add(dep_id)
            for output in outputs_by_id.get(dep_id, ()):  # nearest-first append
                if output not in tg_seen:
                    tg_seen.add(output)
                    task_graph_outputs.append(output)
            nxt.extend(deps_by_id.get(dep_id, ()))
        frontier = nxt

    # THIRD SOURCE (observed imports, Fable5 S3 Root B increment 2): the producer
    # files THIS task's OWN on-disk files actually import. First-pass this is empty
    # (the consumer files do not exist yet — the plan edge carries the surface); at
    # REPAIR time — where the interface oscillation lives — it is accurate, so an
    # UNDECLARED producer surface still reaches the consumer prompt. Reverse-look-up
    # each resolved file to its owning task so the granularity matches the declared
    # edges (task-level outputs); a resolved file with no owner is carried directly.
    observed_outputs: list[str] = []
    if spec is not None and spec.expected_outputs:
        try:
            from codd.implement_oracle_scope import resolve_local_import_targets

            observed_targets = resolve_local_import_targets(
                [str(output) for output in spec.expected_outputs], project_root,
                **({"anticipated_files": anticipated_files} if anticipated_files else {}),
            )
        except Exception:  # pragma: no cover - defensive: never fail the prompt build
            observed_targets = []
        owner_by_output: dict[str, str] = {}
        for task_id, outs in outputs_by_id.items():
            for output in outs:
                owner_by_output.setdefault(output, task_id)
        obs_seen: set[str] = set()
        for target in observed_targets:
            owner = owner_by_output.get(target)
            for output in (outputs_by_id.get(owner) if owner else None) or [target]:
                if output and output not in obs_seen:
                    obs_seen.add(output)
                    observed_outputs.append(output)

    # DISTANCE-1 declared producers: the outputs of THIS task's IMMEDIATE deps only
    # (the first BFS level), NOT the transitive closure.
    tier1_declared: dict[str, set[str]] = {}
    for dep_id in direct_dependencies:
        for output in outputs_by_id.get(dep_id, ()):
            tier1_declared.setdefault(output, set()).add(dep_id)

    # TIER-1 = observed ∪ declared distance-1 (observed = highest priority). Its
    # surface is ALWAYS carried at signature granularity or above (the Root B floor).
    tier1: list[str] = []
    tier1_set: set[str] = set()
    for output in [*observed_outputs, *tier1_declared]:
        if output and output not in tier1_set:
            tier1_set.add(output)
            tier1.append(output)

    # TIER-2 = the rest of the producer union (transitive-beyond-1 + legacy design
    # closure), minus anything already carried at Tier-1.
    tier2: list[str] = []
    tier2_set: set[str] = set()
    for output in [*task_graph_outputs, *design_closure_outputs]:
        if output and output not in tier1_set and output not in tier2_set:
            tier2_set.add(output)
            tier2.append(output)

    return _DependencyArtifactSelection(
        tier1, tier2, direct_dependencies, tier1_declared, outputs_by_id,
        bool(plan_records) and not matched_task,
    )


def _dependency_artifact_files_context(
    project_root: Path,
    config: dict[str, Any],
    dependency_documents: list[DependencyDocument],
    spec: "ImplementSpec | None" = None,
    *, coverage: _DependencyArtifactCoverage | None = None,
    full_prompt_files: set[Path] | None = None,
    withhold: Callable[[str], bool] | None = None,
    draft: _DraftDependencies | None = None,
) -> str | None:
    """On-disk content of the files this task's producers wrote — the binding
    import contract (PART 2).

    ``withhold`` (a test re-derivation) names the producer files it selects by
    path only — no content and no signature.

    For drafts keep the approved assignments, file positions and unused
    budget so the caller can add context without reloading the plan or files.

    THREE UNIONED producer sources, rendered under a TWO-TIER budget (Fable5 S3
    Root B ruling adds the observed-import source + the distance-1 signature floor
    on top of the ts-v9 FIX-1 union):

    0. **Observed imports (highest priority, distance-1).** The producer files THIS
       task's OWN on-disk files actually import — measured at repair time, so an
       UNDECLARED import edge (the plan missed it) still delivers the surface.
    1. **Task-graph closure (primary).** The planner's task-level ``dependencies``
       production graph: the approved task matching ``spec`` (its
       ``source_design_doc`` + ``expected_outputs``) → the TRANSITIVE closure of
       its ``dependencies`` (nearest-first, breadth-first) → those tasks'
       ``expected_outputs``. This is the CORRECT production edge set (a barrel's
       edge list omits ``ast`` but reaches it transitively via
       ``parser_entrypoint → grammar_descent → ast``); the design-elaboration
       closure below missed it entirely, so a consumer never saw its producers'
       real surface at first pass OR at rerun.
    2. **Design-elaboration closure (legacy, preserved).** The derived tasks whose
       ``source_design_doc`` is one of this task's dependency design nodes
       (``dependency_documents`` — the transitive ``depends_on`` closure).

    Language-blind (full content via :func:`_render_dependency_artifact_files`, no
    symbol extraction until the budget forces a name-level degrade). Returns
    ``None`` when neither source yields an existing producer file — a strict no-op
    that stays byte-identical for the edge-less shape (no ``spec`` deps and no
    dependency documents ⇒ the legacy behavior exactly).
    """
    if not dependency_documents and spec is None:
        return None

    selected = _select_dependency_artifact_outputs(
        project_root, config, dependency_documents, spec, match_outputs=coverage is not None,
        draft=draft,
    )
    tier2 = selected.tier2

    # Two-tier budget: Tier-1 (distance-1) full content, degrading to signatures on
    # overflow but NEVER below (with telemetry); Tier-2 gets the remaining budget
    # under the existing full→names→paths ladder. Byte-identical to the shipped
    # single-ladder path when Tier-1 is empty (edge-less/no-observed shape).
    track_full_content = coverage is not None or full_prompt_files is not None or draft is not None
    incomplete_tier1 = set() if track_full_content else None
    incomplete_tier2 = set() if track_full_content else None
    limit = _dependency_artifact_files_prompt_limit(config)
    incomplete_directories: set[str] = set()
    expanded_paths: set[Path] = set()
    tier1_files = list(_read_dependency_artifacts(
        project_root, selected.tier1, incomplete_tier1, declared_producers=selected.tier1_declared,
        outputs_by_id=selected.outputs_by_id,
        exclude_patterns=scan_exclude_patterns(config), expanded_paths=expanded_paths,
        incomplete_directories=incomplete_directories,
    ))
    withheld_sections: list[str] = []
    if withhold is not None:
        withheld = [path for path, _ in tier1_files if _withheld_path(project_root, path, withhold)]
        tier1_files = [item for item in tier1_files if item[0] not in withheld]
        withheld_sections = [_withheld_dependency_entry(path) for path in withheld]
        if incomplete_tier1 is not None:
            incomplete_tier1.update(withheld)
    tier1_sections, tier1_used = _render_tier1_dependency_artifacts(
        project_root, tier1_files, limit, incomplete=incomplete_tier1,
        signed=draft.signed if draft is not None else None,
    )
    # Record label positions in the unmodified context, including path-only
    # entries. Neither the artifact budget nor the file blocks include labels.
    if draft is not None and draft.tasks:
        draft.near.update(tier1_files)
        draft.omitted.update(incomplete_tier1 or ())
        draft.remaining = limit - tier1_used
        offset = sum(len(section) + 2 for section in withheld_sections)
        for (path, _), section in zip(tier1_files, tier1_sections):
            target = _test_reference_path(project_root, path)
            if target is not None:
                draft.offsets.setdefault(_test_reference_id(target), offset)
            offset += len(section) + 2  # Joined by a blank line below.
    tier1_sections = [*withheld_sections, *tier1_sections]
    if expanded_paths:
        tier2 = [path for path in tier2 if project_root / path not in expanded_paths]
    remaining = max(0, limit - tier1_used)
    tier2_block = _render_dependency_artifact_files(
        project_root, tier2, remaining, incomplete=incomplete_tier2,
        draft=draft if draft is not None and draft.near and draft.remaining > 0 else None,
        **({"withhold": withhold} if withhold is not None else {}),
    )

    if full_prompt_files is not None:
        full_prompt_files.update(
            project_root / path for path, _ in tier1_files if path not in (incomplete_tier1 or ())
        )
        full_prompt_files.update(project_root / path for path in tier2 if path not in (incomplete_tier2 or ()))

    if coverage is not None and spec is not None:
        # Existing-output coverage handles files this task owns. Leave the
        # rendered prompt and its budget accounting intact for all commands.
        own_outputs = {project_root / path for path in (*spec.expected_outputs, *spec.output_paths)}
        coverage.unmatched_plan_task = selected.unmatched_plan_task
        coverage.incomplete_near_dependencies = (
            bool(incomplete_directories)
            or any(dep_id not in selected.outputs_by_id for dep_id in selected.direct_dependencies)
            or any(project_root / path not in own_outputs for path in incomplete_tier1 or ())
        )
        coverage.incomplete_distant_artifacts = len(
            {project_root / path for path in incomplete_tier2 or ()} - own_outputs
        )

    parts = list(tier1_sections)
    if tier2_block:
        parts.append(tier2_block)
    if not parts:
        return None
    return "\n\n".join(parts)


def build_mechanical_contract_context(
    project_root: Path | None,
    config: dict[str, Any],
    *,
    profile: Any | None = None,
    target_files: list[str] | None = None,
) -> str:
    """Assemble the three profile-DATA MECHANICAL-CONTRACT blocks as one string.

    In order, joined by a blank line: NAMESPACE-coherence, MODULE-SPECIFIER-
    coherence, RUNTIME-DEPENDENCY declaration. A block the stack does not declare
    is omitted; the result is ``""`` for a stack that declares none (a namespace-
    less / path-relative / manifest-less stack).

    Extracted verbatim from ``_build_implementation_prompt`` so the SAME mechanical
    contract that pins a FIRST-PASS implement prompt also pins the REPAIR
    regeneration prompt (v3.35.0 regeneration parity — the monotonicity invariant
    "repair's mechanical contract ⊇ the first-pass's"). Pure + deterministic +
    profile-DATA dispatch: every block is resolved from the language DATA row / the
    resolved :class:`~codd.project_types.LayoutProfile`, so this logic carries NO
    ``language ==`` branch and NO domain/framework literal. ``profile`` is the
    already-resolved profile (the first-pass caller passes the one it resolved for
    the layout/placement blocks); when ``None`` it is resolved from ``project_root``
    + ``config`` so a caller without one (the repair engine) supplies only those.
    ``target_files`` is accepted for call-site symmetry and reserved for a future
    per-file arm — the three current blocks are project/language-level and do not
    consume it. May raise on a broken config; callers wrap it exactly as the inline
    assembly was wrapped (a projection failure must never break generation/repair).

    Per-block rationale (enforced by the native oracle, not this seam):

    - NAMESPACE (``resolve_namespace_guidance``): pins the first-party namespace
      convention so independently-(re)generated files cannot split on it (csharp
      exprcalc: a namespace segment sharing a type's name shadowed it → CS0234).
      ``None`` for a stack that declares no namespace rule.
    - MODULE-SPECIFIER (``resolve_module_specifier_guidance``): pins the relative-
      import-specifier convention (TS NodeNext: the explicit ``.js`` extension, else
      TS2835). ``None`` for a path-relative stack.
    - RUNTIME-DEPENDENCY (``resolve_runtime_dependency_guidance``): the obligation to
      declare a self-imported third-party runtime package in the manifest (TS: an
      undeclared ``import express`` → TS2307). ``None`` for a manifest-less stack.
    """
    del target_files  # reserved for a future per-file arm; see docstring.
    project = config.get("project") or {}
    language = _normalize_implementation_language(project.get("language"))
    if profile is None:
        from codd.project_types import resolve_layout_profile

        scan = config.get("scan") if isinstance(config.get("scan"), dict) else {}
        profile = resolve_layout_profile(
            language=project.get("language"),
            project_name=project.get("name"),
            source_dirs=scan.get("source_dirs") if isinstance(scan, dict) else None,
            test_dirs=scan.get("test_dirs") if isinstance(scan, dict) else None,
            config=config,
            project_root=project_root,
        )
    from codd.languages import (
        resolve_module_specifier_guidance,
        resolve_namespace_guidance,
        resolve_runtime_dependency_guidance,
    )

    namespace_block = (
        resolve_namespace_guidance(
            language,
            package_name=getattr(profile, "package_name", None),
        )
        or ""
    )
    module_specifier_block = resolve_module_specifier_guidance(language) or ""
    runtime_dependency_block = (
        resolve_runtime_dependency_guidance(
            getattr(profile, "toolchain_dependencies", None)
        )
        or ""
    )
    return "\n\n".join(
        block
        for block in (namespace_block, module_specifier_block, runtime_dependency_block)
        if block
    )


def _test_writing_guidance(
    e2e_modality: str | None, *, browser_automation: bool = True, implementation_guidance: bool = True,
) -> str:
    guidance = (
        "Elapsed-time measurements:\n"
        "- When a test measures elapsed time, define for each measured target where it starts, completes and fails, "
        "correlate them on one monotonic clock, check the measuring path against a response whose completion is known "
        "and one that is cut short, and on failure record which events and times the verdict used.\n\n"
        "Test-only certificates:\n"
        f"{generator_module.TEST_CERTIFICATE_RULE}\n\n"
        "Delayed effects:\n"
        "- When an action's effect appears later or in another process, wait with a timeout for the "
        "expected state before asserting it. A single read immediately after the action may occur "
        "before the effect appears. Keep the direct assertion and put the wait before it. "
        "Waiting for a response, request completion, or an action to return does not wait for "
        "the expected state.\n\n"
        "Deterministic tests:\n"
        "- A check must not depend on incidental scheduling between concurrent operations: which one "
        "starts first, whether two happen to overlap, or how long a wait happens to take. Such a check "
        "can fail a correct implementation.\n"
        "- When the design requires an operation to run while another is in progress, synchronize "
        "them: start the other operation, confirm that it is in progress, then start the measured "
        "operation, and keep the other one active as required. Only this setup step may be retried. "
        "If the required condition still cannot be established, the test must fail as a setup error; "
        "it must never pass, skip, or drop the measurement.\n"
        "- A measurement taken under the design's conditions that violates the design's limit is a "
        "real failure. Do not retry it, discard it, or average it away.\n"
        "- Compare timestamps only on the same clock and only for events whose relative order the design specifies.\n\n"
        "Selectable tests:\n"
        "- Any test file or single test must be runnable on its own, and a run that selects specific "
        "files or tests must pass when the selected tests pass. The verification harness runs tests "
        "that way.\n"
        "- A whole-suite check (for example, that every behavior, operation or requirement has passing "
        "evidence) must run in every run of the whole suite and fail that run when evidence is missing. "
        "It must not change the result of a run that selects specific files or tests; the selected "
        "tests' own checks still apply.\n"
        "- Decide whether a run is selected from the files or tests the runner will actually collect "
        "(for example, pytest's `config.args` when collection starts), not from how the command line "
        "was written. A run whose collection arguments name only the configured test roots is a run "
        "of the whole suite.\n\n"
    ) if implementation_guidance else ""

    if e2e_modality is None:
        return guidance

    guidance += (
        "Suite execution:\n"
        "- Run the whole selected suite, collect every failure, and only then start repair. "
        "Do not configure the run to stop at the first failure.\n\n"
    )
    if e2e_modality == "none":
        return guidance

    isolation = "run-unique paths or identifiers"
    if e2e_modality != "browser":
        isolation += ", or an isolated temporary workspace"
    guidance += (
        "End-to-end tests:\n"
        "- Keep shared end-to-end helpers for startup, authentication, data setup and assertions "
        "in one dedicated location specified by the project. Import shared helpers from that location.\n"
        "- If a shared resource cannot be started again while running, have one helper manage startup "
        "and shutdown across test files, isolate each test's state and release the resource even on failure. "
        "Callers must borrow the running instance or wait for it to stop before requesting another.\n"
        f"- When an end-to-end test changes persistent state, use {isolation}. "
        "Ensure explicit cleanup/idempotent teardown even on failure.\n"
        "- When an end-to-end test needs existing records, set up or idempotently reset those "
        "preconditions in the test or its fixture. Do not trust mutable shared seed state unless "
        "the test recreates it or verifies that it is unchanged.\n"
        "- For stored records that the application can create and a scenario needs but does not exercise, "
        "prefer the lightest setup that leaves "
        "the same stored data as the application would write, within the isolation and cleanup rules above; "
        "when no such setup exists, create them through the application. Perform every step the design "
        "requires the scenario to exercise through its real entry point or trigger. Choose setup methods "
        "that the project's test strategy, design, and configuration allow.\n"
    )
    if e2e_modality == "browser":
        guidance += (
            "- When a scenario creates or updates records, use identifiers unique to the run "
            "for those records.\n"
            "- In HTTP integration tests, send requests with a real HTTP client against the running "
            "application or through the application's actual request stack.\n"
            "- Every test that makes an HTTP request MUST assert each response status is < 500 "
            "BEFORE any business-logic assertions.\n"
            "- For each HTTP request made in an end-to-end test, including redirects and browser "
            "requests, check the expected status and inspect the response body for the designed "
            "content or data contract, including declared fields, types and values. "
            "For rendered responses, check the required content and "
            "the absence of forbidden content or links.\n"
            f"{generator_module.REJECTED_INPUTS_RULE}\n"
            "- For end-to-end tests of declared routes, confirm that the actual application exposes "
            "the route. If a required endpoint is unimplemented, make the collected test fail visibly "
            "and identify the missing endpoint. Do not skip or omit that test.\n"
        )
        if browser_automation:
            guidance += (
                "- Assert both URL and visible content after navigation, including when opening a "
                "page directly. Check at least one expected visible element on the destination page.\n"
                "- Immediately after opening a page or submitting a form, check that the response "
                "status is < 500 before asserting page content.\n"
            )
    elif e2e_modality == "cli":
        guidance += (
            "- End-to-end tests must invoke the built/installed command as a subprocess. "
            "In these tests, pass explicit arguments and control the working directory. Assert the exit code "
            "(non-zero for invalid usage), relevant standard output and error or structured values, "
            "and the expected changes to files, including contents where the design specifies them.\n"
        )
    elif e2e_modality == "device":
        guidance += (
            "- In tests of a device UI, use the platform's UI automation and element locators to "
            "assert that required labels and text are visible and forbidden actions and text are absent.\n"
        )
    return guidance


def _apply_prompt_edits(prompt: str, edits: list[tuple[int, int, str]], prefix_length: int = 0) -> str:
    """Apply the builder's insertions and disk instructions without searching quoted text."""
    if not edits:
        return prompt
    parts = []
    cursor = 0
    for start, end, text in sorted(edits, key=lambda edit: edit[:2]):
        parts.extend((prompt[cursor:prefix_length + start], text))
        cursor = prefix_length + end
    parts.append(prompt[cursor:])
    return "".join(parts)


def _build_implementation_prompt(
    *,
    config: dict[str, Any],
    design_context: DesignContext,
    spec: ImplementSpec,
    dependency_documents: list[DependencyDocument],
    conventions: list[dict[str, Any]],
    coding_principles: str | None,
    design_md_content: str | None = None,
    screen_flow_content: str | None = None,
    screen_flow_routes: list[str] | None = None,
    impl_steps_context: _ImplementationStepsContext | None = None,
    full_document_paths: set[Path] | None = None,
    feedback: str | None = None,
    feedback_outputs: DeclaredOutputs | None = None,
    capabilities: ProjectCapabilities | None = None,
    project_root: Path | None = None,
    existing_output_coverage: _ExistingOutputCoverage | None = None,
    dependency_coverage: _DependencyArtifactCoverage | None = None,
    disk_edits: list[tuple[int, int, str]] | None = None,
    draft_edits: list[tuple[int, int, str]] | None = None,
    disk_feedback: str | None = None,
    rederivation: _RederivationScope | None = None,
) -> str:
    # ``rederivation`` is set for a test re-derivation: the implementation under
    # test is named by path, never shown, and the tests being re-derived are
    # shown in full. Unset, the prompt is unchanged.
    withhold = rederivation.withholds if rederivation is not None else None
    # Default to UI-capable so untyped/legacy (web-ish) projects keep emitting the
    # UI wrapper guidance exactly as before; only an explicit no-UI capability set
    # suppresses UI-specific wrapper vocabulary.
    has_ui = capabilities is None or capabilities.user_interface
    # E2E modality drives the e2e-contract (no-runtime-import) test rule below.
    # Default to the conservative ``cli`` baseline (``ProjectCapabilities``'s own
    # default) so an untyped project still gets the no-runtime-import guidance,
    # while an explicit browser/device modality (which legitimately imports a
    # client/runtime in its e2e layer) does NOT.
    e2e_modality = "cli" if capabilities is None else capabilities.e2e_modality
    project = config.get("project") or {}
    frameworks = project.get("frameworks") or []
    language = _normalize_implementation_language(project.get("language"))
    language_name = LANGUAGE_DISPLAY_NAMES.get(language, language)
    preferred_extensions = _implementation_language_extensions(language)
    default_extension = _default_generated_extension(language)
    code_fence_language = LANGUAGE_CODE_FENCE_MAP.get(language, language)
    framework_text = ", ".join(str(item) for item in frameworks) if frameworks else "(unspecified)"
    if frameworks:
        framework_guidance = f"- Honor the configured framework stack ({framework_text}) when relevant."
    else:
        framework_guidance = f"- Use idiomatic {language_name} patterns for the target project."

    if _ui_variant_extension(language) is not None and len(preferred_extensions) > 1:
        jsx_extension = preferred_extensions[1]
        extension_guidance = (
            f"- If the work needs JSX-style UI components, emit {jsx_extension} files. "
            f"Otherwise prefer {default_extension} files."
        )
    elif len(preferred_extensions) > 1:
        extension_guidance = (
            f"- Use {default_extension} files by default. "
            f"Additional allowed extensions for this language family: {', '.join(preferred_extensions)}."
        )
    else:
        extension_guidance = f"- Use {default_extension} files for generated source unless the design explicitly requires another file type."

    output_text = ", ".join(spec.output_paths)
    example_output = spec.output_paths[0]
    # Use the same file/directory rule as output creation and completeness.
    from codd.greenfield.pipeline import _KIND_SOURCE, _KIND_TEST, _declared_output_is_file_path

    if not _declared_output_is_file_path(example_output):
        example_output = f"{example_output.rstrip('/')}/<filename>{default_extension}"
    lines = [
        "You are generating implementation code from CoDD design documents.",
        f"Project name: {project.get('name') or '(unknown)'}",
        f"Primary language: {language}",
        f"Framework stack: {framework_text}",
        f"Design node: {design_context.path.as_posix()} ({design_context.node_id})",
        f"Requested design: {spec.design_node}",
        f"Output paths: {output_text}",
    ]

    def add_output_instruction(text: str, disk_text: str) -> None:
        if disk_edits is not None:
            # Offsets refer to the joined prompt, including multiline elements.
            start = sum(len(line) + 1 for line in lines)
            disk_edits.append((start, start + len(text) + 1, disk_text + "\n" if disk_text else ""))
        lines.append(text)

    # Offsets in the original prompt, shared with delivery-format edits. Direct
    # callers want the model prompt; generation defers insertion until routing.
    additions = [] if draft_edits is None else draft_edits

    def add_draft_guidance(*text: str, offset: int = 0) -> None:
        start = sum(len(line) + 1 for line in lines) + offset
        additions.append((start, start, "\n".join(text) + "\n"))

    has_task = bool(spec.task_title or spec.task_description)
    if has_task:
        # A design document commonly backs SEVERAL separate derived tasks (its
        # "Requested design" above is the shared DOCUMENT, not this task) — so
        # without this block the model has no way to tell which slice of that
        # document THIS invocation owns, and may act on a sibling task's part
        # of the document instead of (or in addition to) this one. See the
        # 2026-07-02 ExprCalc Python greenfield dogfood: task
        # ``add_doctest_worked_examples`` and ``implement_zero_dependency_
        # verification_script`` share one design doc; without a scope
        # boundary the model attempted unrelated sibling-task output instead
        # of this task's own declared source-file edits.
        lines.extend(
            [
                "",
                "YOUR SPECIFIC TASK FOR THIS INVOCATION (release-blocking scope boundary):",
                f"- Task: {spec.task_title or spec.design_node}",
            ]
        )
        if spec.task_description:
            lines.append(f"- Description: {spec.task_description}")
        lines.append(
            "- The design document below may describe OTHER tasks, sections, or follow-up work beyond "
            "this one — a single design document commonly backs several separate tasks. Implement ONLY "
            "the task described above in this response. Do not implement an unrelated section or a "
            "sibling task's deliverable just because the document also mentions it."
        )
    declared_deliverables = [str(out).strip() for out in spec.expected_outputs if str(out).strip()]
    withheld_deliverables: list[str] = []
    if withhold is not None:
        withheld_deliverables = [
            out for out in declared_deliverables
            if (_withheld_path(project_root, out, withhold) if project_root is not None else withhold(out))
        ]
        declared_deliverables = [out for out in declared_deliverables if out not in withheld_deliverables]
    if withheld_deliverables:
        lines.append("")
        lines.append(
            "Declared outputs of this task that are NOT part of this invocation "
            f"({_WITHHELD_FROM_REDERIVATION}; do not emit them):"
        )
        lines.extend(f"- {out}" for out in withheld_deliverables)
    test_feedback = feedback_outputs is not None
    assigned = rederivation is None and bool(declared_deliverables) and (has_task or test_feedback)
    assigned_kinds = _assigned_output_kinds(declared_deliverables, config, feedback_outputs) if assigned else set()
    # Node IDs alone do not specify files. The output path can be the only
    # place to implement the declared symbol.
    assigned_paths = assigned and not test_feedback and any(":" not in out for out in declared_deliverables)
    draft = assigned_paths and feedback is None
    draft_dependencies = None
    reference_start = 0
    extra_output_files = assigned_paths and any(
        path not in declared_deliverables and _declared_output_is_file_path(path) for path in spec.output_paths
    )
    if feedback_outputs is not None:
        # The feedback round supplies the owner's full write scope, even for a
        # single example. Keep it intact for coordinated repairs and routing.
        lines.extend(["", "DECLARED OUTPUTS — permitted repair scope:"])
        lines.extend(f"- {out}" for out in declared_deliverables)
        # Show only the first excluded path below a writable directory. Other
        # owners' unrelated claims and descendants of excluded trees stay out.
        exclusions = sorted(
            path.as_posix() + ("/" if directory else "")
            for path, directory in feedback_outputs.excluded.items()
            if ".." not in path.parts and not feedback_outputs.excludes(path.parent)
            and any(feedback_outputs.paths.get(parent) for parent in path.parents)
        )
        if exclusions:
            lines.append("Excluded from repair — do not edit or submit these paths, even if listed in approved steps:")
            lines.extend(f"- {path}" for path in exclusions)
        lines.extend([
            "- Make the smallest necessary repair to the root cause. Reported cases may be a subset. Fix variants with the same "
            "cause and make necessary coordinated changes within this scope. Leave unrelated passing files and "
            "code untouched and do not resubmit unchanged files.",
            "- Keep the original task, all approved steps, design and verification requirements as constraints. "
            "Keep tests executable with genuine assertions. For a cause outside this scope, leave outputs "
            "unchanged and follow the feedback's reporting instructions instead of the delivery rules below.",
        ])
        if feedback_outputs.recipient == "test":
            lines.append(
                "- If you cannot write the report to disk, return only one FILE block with the specified report path "
                "in its header and the JSON object as its body."
            )
    elif declared_deliverables:
        # Declared-deliverable contract (v3.17.0): a task's expected outputs are
        # otherwise shown only as existing-file CONTEXT, never as the contract this
        # invocation must fulfil. A task declaring both a source and a test file was
        # producing only the source (the model framed the whole task as source-only),
        # and the kind gate then hard-failed a task the model could satisfy. State the
        # declared deliverables verbatim and require ALL declared kinds.
        lines.append("")
        lines.append("DECLARED DELIVERABLES for this task — you MUST produce every one:")
        lines.extend(f"- {out}" for out in declared_deliverables)
        lines.append(
            "- Produce EVERY declared deliverable listed above. If both a source file and a "
            "test file are declared, author BOTH — a real, executable test that exercises the "
            "behavior AND its source. Producing only one kind is a task-contract violation. Do "
            "NOT author an empty, skipped, or assertion-free test to satisfy this — write the "
            "source and a genuine test; a coverage/authenticity gate rejects hollow tests."
        )
        if assigned_paths:
            lines.append(
                "- Broader output paths and approved steps do not expand these declarations. Use other tasks' "
                "steps for integration only. Do not produce their deliverables. Share the designated helpers "
                "and add no undeclared files. "
                "Honor declarations of files, directories and patterns as given."
            )
        # Keep references beside the assignment, using the approved plan read
        # later for dependency artifacts. Configured targets take precedence.
        if draft and len(assigned_kinds) == 1 and not _configured_output_path_groups(config):
            draft_dependencies = _DraftDependencies()
            reference_start = sum(len(line) + 1 for line in lines)
    lines.extend(
        [
            "",
            "Mandatory instructions:",
            f"- Generate concrete production-oriented {language_name} source files.",
            framework_guidance,
            "- Reflect security, data boundaries, authentication, authorization, and auditability explicitly where the design requires them.",
            "- Treat behavioral contracts in the design as release-blocking: if one artifact produces, stores, emits, returns, restores, consumes, reflects, or derives a value/state, wire every side of that chain in executable code rather than leaving a stub, fixture, in-memory placeholder, static label, or unused response field.",
            "- Preserve trigger fidelity: automatic triggers, thresholds, timers, callbacks, stream events, retries, and cross-actor reflections must be implemented at the actor-facing/public boundary described by the design. A manual shortcut or direct lower-layer call is not equivalent unless the design explicitly declares that lower layer as the public surface.",
            "- For percentages, counts, durations, scores, thresholds, and latest/last values, implement the measurement source, durable persistence or derivation rule, readback path, consumer usage, and boundary behavior.",
            "- For UI files or user-facing strings, write production user copy only; never surface design rationale, test/demo/sample labels, implementation assumptions, TODOs, internal process, or environment notes as visible text.",
        ]
    )
    if draft and _KIND_SOURCE in assigned_kinds:
        add_draft_guidance(
            "- Trace a normal operation through the next request or read. Apply the actual sender and receiver "
            "policies and defaults. Compare what survives filtering with what the next verifier requires. "
            "Within your scope, ensure permitted data reaches it without weakening validation, authentication or confidentiality.",
            "- For a handled failure, roll back the whole failed unit as required and prevent unintended side "
            "effects. Give the caller a visible, distinguishable failure, separate from success, overload and "
            "unhandled errors. Preserve specified responses, permissions and secrecy. Do not invent a fixed "
            "response value when the design leaves it open.",
            "- If an early return could lose the result, finish receiving or safely dispose of ordinary finite "
            "input within deadlines and safety limits. Preserve early rejection of invalid or oversized input, "
            "streaming, intentional cancellation and handoff.",
        )
    if _KIND_SOURCE in assigned_kinds and e2e_modality == "browser":
        lines.append(
            "- When a browser client handles a finite, non-streaming response itself, read any body to completion "
            "exactly once before leaving any branch, even on errors or when discarding it. Respect empty and "
            "absent bodies, intentional cancellation and handoff to callers. Preserve specified values, timing, "
            "visible errors and state without test-only behavior."
        )
    lines.append(
        "- The tool will prepend traceability comments to each generated file; do not emit separate metadata files."
    )
    add_output_instruction(
        "- Do not emit prose, explanations, Markdown headings, YAML, TODOs, placeholders, or file descriptions outside the required FILE blocks.",
        "",  # Both final answer formats below already exclude these.
    )
    lines.append("- Every generated file path must stay under one of the output paths shown above.")
    root_patterns = _root_artifact_patterns_from_config(config)
    if root_patterns:
        exception = (
            "- EXCEPTION: repository-level infrastructure files matching "
            f"{', '.join(root_patterns)} belong at the REPOSITORY ROOT — "
        )
        add_output_instruction(
            exception + "emit them with their repo-root path (e.g. === FILE: .github/workflows/ci.yml ===), "
            "never nested inside the output paths.",
            exception + "use their repo-root path for delivery, never nested inside the output paths.",
        )
    lines.extend(
        [
            extension_guidance,
            "- Favor small coherent modules rather than one monolithic file.",
            "- Cross-file imports may use relative imports or project-local aliases, but keep the output internally coherent.",
            "",
        ]
    )

    # PACKAGE-LAYOUT & IMPORT-COHERENCE CONTRACT (2026-07-03): project the
    # verify-stage import-coherence gate's package-root + import-style rules onto
    # the prompt, read from the SAME LayoutProfile the gate reads
    # (resolve_layout_profile → the truth source check_import_coherence uses).
    # Without it the model freelances the package name + import style: the
    # ExprCalcPy Python greenfield laid source in `src/exprcalc/` while the harness
    # owns `src/exprcalcpy/`, and unit tests bare-imported `evaluator`/`parser` —
    # both rejected by the gate (source_outside_package / bare_basename_import)
    # with no way to prevent it up front. Same data-driven seam as
    # resolve_test_framework_guidance / render_vb_contract: language-free, no
    # hardcoded package name (all from the profile), and a strict no-op ("") for a
    # path-relative stack (TS). Applies to BOTH source and test tasks (source-under-
    # package for source, package-absolute imports for tests). Skipped when
    # project_root is unavailable (DI/standalone callers).
    layout_profile = None
    if project_root is not None:
        try:
            from codd.import_coherence import render_import_coherence_contract
            from codd.project_types import (
                render_layout_placement_contract,
                resolve_layout_profile,
            )

            scan = config.get("scan") if isinstance(config.get("scan"), dict) else {}
            layout_profile = resolve_layout_profile(
                language=project.get("language"),
                project_name=project.get("name"),
                source_dirs=scan.get("source_dirs") if isinstance(scan, dict) else None,
                test_dirs=scan.get("test_dirs") if isinstance(scan, dict) else None,
                config=config,
                project_root=project_root,
            )
            layout_block = render_import_coherence_contract(layout_profile)
            # NAMESPACE / MODULE-SPECIFIER / RUNTIME-DEPENDENCY mechanical-contract
            # blocks, assembled by the shared ``build_mechanical_contract_context``
            # builder (each pinned from the SAME LayoutProfile / language DATA row).
            # Extracted so the identical mechanical contract also flows to the REPAIR
            # regeneration prompt (v3.35.0 regeneration parity); byte-identical to the
            # former inline assembly for this first-pass caller. See the builder
            # docstring for the per-block rationale (CS0234 / TS2835 / TS2307).
            mechanical_block = build_mechanical_contract_context(
                project_root, config, profile=layout_profile
            )
            # LAYOUT-PLACEMENT CONTRACT (2026-07-04): project the harness-owned
            # test-root / source-root / scaffold-owned-config topology onto the
            # SAME prompt, read from the SAME LayoutProfile. Complements the
            # import contract (which for a path-relative stack like TS/JS is a
            # strict no-op): without it the JS greenfield freelanced ``test/`` for
            # unit specs while the harness owns ``tests/``, the fence dropped the
            # file, and the declared 'test' deliverable read as never produced →
            # hard StageError. Language-free, data-driven, no-op ("") for Go.
            placement_block = render_layout_placement_contract(layout_profile)
        except Exception:  # noqa: BLE001 — a projection failure must never break generation.
            layout_block = ""
            placement_block = ""
            mechanical_block = ""
        if layout_block:
            lines.extend([layout_block, ""])
        if placement_block:
            lines.extend([placement_block, ""])
        if mechanical_block:
            lines.extend([mechanical_block, ""])

    targets_tests = _spec_targets_tests(spec, config)
    if targets_tests:
        test_framework = resolve_test_framework_guidance(language)
        if test_framework is not None:
            lines.extend(
                [
                    f"Test framework (release-blocking — this project's verify command executes {test_framework.name} "
                    "directly; a test file it cannot collect counts as a failed verification, never a passing one):",
                    f"- Write every test using {test_framework.name}'s own test-declaration API. Idiomatic example:",
                    test_framework.example.rstrip(),
                    f"- Do not use a different test framework or a different language runtime's own built-in test "
                    "module (e.g. Node's built-in `node:test`) even if a design document or another convention "
                    "discusses minimizing third-party dependencies — that convention governs the shipped code's "
                    f"runtime dependencies, never the test runner itself; {test_framework.name} is what this "
                    "project's verify step actually runs, and that choice is fixed by the project's scaffold.",
                    "",
                ]
            )

        # VB CONTRACT PROJECTION (2026-07-03): enumerate the CLOSED verifiable-
        # behavior id list + assertion-quality + coverage-is-completion rules,
        # read from the SAME truth source the deterministic gate reconciles
        # against (collect_declared_vb_ids → load_verifiable_behaviors). The
        # abstract marker rules below tell the model HOW to mark; without the
        # concrete closed id list the model invents ids (acceptance-criterion
        # ids like AC-10 leaking into vb= markers, descriptive inventions like
        # VB-TOK-NONZERO-POSITION) and the marker-authenticity gate then rejects
        # them as orphans with no way to prevent it up front. This is the same
        # data-driven injection seam as resolve_test_framework_guidance: it is
        # opt-in per-language ONLY for the assertion-idiom extra_guidance; the
        # closed-list + 3 rules are language-free. Skipped when project_root is
        # unavailable (DI/standalone callers) or the project declares no VB
        # table (render returns "").
        if project_root is not None:
            try:
                from codd.verifiable_behavior_audit import (
                    collect_declared_vb_ids,
                    render_vb_contract,
                )

                declared_vbs = collect_declared_vb_ids(project_root, config=config)
                contract_block = render_vb_contract(
                    declared_vbs,
                    extra_guidance=resolve_assertion_guidance(language),
                )
            except Exception:  # noqa: BLE001 — a projection failure must never break generation.
                contract_block = ""
            if contract_block:
                lines.extend(["", contract_block])

        lines.extend(
            [
                "Verifiable-behavior traceability markers (release-blocking — the implement stage gate fails the build on any gap):",
                "- The design and its dependencies list `VB-<id>` in the first column of the traceability table. Reconcile EVERY declared VB id against the tests you write. Prove each observable behavior by running the system under the specified conditions and asserting on the observed result. Mark the proving test with `codd: covers vb=<id>`. Use `codd: blocked vb=<id> reason=<short_reason>` only for a behavior no project test run can observe. Never leave a declared VB silently uncovered.",
                f"- {VB_TEST_EXECUTION_GUIDANCE}",
                f"- {VB_BLOCKER_SCOPE_GUIDANCE}",
                "- A `codd: covers vb=<id>` marker is a CLAIM that the test proves that behavior. Only attach it to a test that (a) is actually executed — not `it.skip`/`test.todo`/`describe.skip`/`@pytest.mark.skip`/disabled — and (b) contains at least one assertion that would FAIL if the behavior were broken. A marker on an empty test, a skipped test, or a smoke test with no assertion is a false coverage claim and the authenticity gate will reject it. If no proving test exists, create or extend a real one FIRST, then mark it — do not add the marker to make the gate pass.",
                "- One marker per behavior, placed inside the test file as a line comment in the TARGET LANGUAGE's own comment syntax, immediately above the proving test; the marker text after the comment prefix is identical across languages. Example (pytest): `# codd: covers vb=VB-07` directly above `def test_rejects_missing_id(): ...` whose body asserts the rejection. Example (vitest): `// codd: covers vb=VB-07` directly above `it('rejects missing id', () => { expect(...).toThrow(); })`. Example (Go): `// codd: covers vb=VB-07` directly above `func TestRejectsMissingID(t *testing.T) { ... }` whose body calls `t.Fatal`/`t.Error` (or a testify assertion) when the behavior is broken. For any other language, use that language's line-comment prefix (`#`, `//`, `--`, …) with the same `codd: covers vb=<id>` text.",
                "- A new test may cover multiple VBs with the same setup, action and observation. "
                "Keep all inputs and boundary cases. Give each VB its own direct assertion and marker, one marker per VB on consecutive comment lines immediately above the test. Keep tests separate if one failure would hide another independent check.",
                "",
                "Scoped assertions (precision, not weakening):",
                "- When a test asserts a CONTENT constraint over rendered or serialized output (e.g. \"displayed amounts contain no decimal point\", \"no personal data appears in the response\", \"every listed price shows a currency symbol\"), assert ONLY against the specific values or elements the constraint governs: parse and read the relevant nodes/fields under test (DOM elements, table cells, the parsed JSON values, the matched record), not the whole response body.",
                "- Do NOT enforce such a constraint with a regex, substring, or scan over the entire response/document. Full output carries standard scaffolding the constraint never meant to govern (markup metadata and attribute defaults, document preamble, framework boilerplate, asset/version query strings, generated ids) that can coincidentally match the pattern and FALSE-fail a correct implementation.",
                "- Still assert the constraint fully — keep proving every declared behavior — just bind each assertion to its subject under test rather than to incidental document scaffolding. Precise scoping makes the test stronger, not weaker.",
                "- Bind an assertion to an exact surface form — a verbatim message substring, exact output bytes, an exact ordering or layout — ONLY when the design or its dependency documents pin that surface form; when they pin it, assert it verbatim and do not weaken it, because a deviation from a pinned form is a real defect the test must keep RED.",
                "- When the documents pin an OUTCOME but not its surface form (an error condition, a computed value, a status), assert the semantic property the documents actually pin: the error/exception type and that it signals the designed condition, the parsed or typed value rather than its rendered string, the presence of the designed fields — never incidental wording, token spelling, whitespace, or formatting the documents left free. An unpinned surface form is implementation freedom; binding a test to it turns a correct implementation that merely words its result differently into a false failure.",
                "- Precision, not weakening: choosing a pinned property over an unpinned surface form must never soften the check — every assertion must still FAIL when the designed behavior is broken.",
                "- The same pinnedness rule governs the SHAPE of a produced value — the names of its properties or fields, whether a given key is present, the discriminator/tag string that selects one variant of a result — even when that shape is invisible to a type system. When you assert such a shape through means a typechecker cannot see (string-keyed lookups into a returned value, membership/`in`-style key-presence checks, property-name matcher assertions, reflection or dictionary lookups), every property name, key, or tag string you assert must be verbatim-traceable to the design's pinned surface OR to a declaration in the injected dependency-produced files below. A shape the documents never pinned is implementation freedom — assert the semantic outcome the documents DO pin (the resulting behavior, the typed value, the designed condition), not a guessed field layout.",
                "- Where the project provides a type system, PREFER importing the producer's declared types and asserting the produced value through typed access, so the compiler proves the shape binding instead of a stringly-typed probe that can drift silently. Reserve type-invisible key/tag assertions for shapes the documents pin that no producer exports as a checkable type. This is the same non-weakening rule as the pinned-surface case: a type-invisible shape assertion must still FAIL when the designed shape is wrong.",
                "",
                "Test-helper import coherence (release-blocking — a missing helper symbol crashes the whole suite at collection):",
                "- Shared test utilities (fixtures, builders, assertion helpers, I/O wrappers) belong in ONE canonical location — a single helper module/package or the test `conftest` — and every test that needs them must import them from that same canonical location. Do not invent a different helper module per test or split the same helper across files.",
                "- That canonical location MUST actually define (or, if it is a package `__init__`, re-export) EVERY symbol the tests import from it. Never import a name that is not defined anywhere in the test tree. If a package `__init__` is the shared surface, its re-exports must match the symbols the tests import exactly — no missing names, no imports of names the helpers never provide.",
                "- Keep the import dialect for in-test-tree helpers consistent across the suite (one canonical form), so the helpers and their importers always agree.",
                "- When the shared surface is a package, import from the package only the names its `__init__` defines or re-exports. Import what a module inside that package defines from the module's own dotted path, and do not import the module itself as a name of the package.",
                "- When you choose the name of a helper module or package in the test tree, avoid a name that the standard library or a project dependency already uses: an import of that name is ambiguous between the two.",
                "",
                "Structural / architecture governance tests are DESIGN-GATED (do not invent them):",
                "- A generated test must NOT read, glob, or parse the project's OWN source tree, nor assert its internal module/layer/dependency structure (which internal unit may depend on which, package/boundary direction, an allowed-dependency map), UNLESS the design documents EXPLICITLY declare such a governance/architecture test as a required behavior.",
                "- WHEN the design does declare one, derive the allowed-dependency / structure data VERBATIM from the dependencies the design itself declares — do NOT hand-author a layer map or an allowed-imports table inside the test. An invented copy of the dependency contract is a second source of truth that can itself be wrong; a declared governance test READS the declared structure, it does not restate it.",
                "- Absent such a declaration, do not generate a structural gate at all: assert the system's designed BEHAVIOR, not the shape of its source tree. The project's own toolchain owns its architecture, and a self-authored structural probe only adds a drift axis.",
                "",
                "Executed evidence only (a test must not wait for a person):",
                "- You may prepare inputs and expected values. Base the verdict only on results obtained by exercising the system in this run. For explicitly required static checks, inspect the current artifact directly. Fail the test if the specified conditions are not met or the test cannot observe the result in this run. Use synthetic results only to unit-test the checker.",
                "- Do NOT write a test that reads a record a person fills in and passes or fails on its contents, and do not create such a record as an output file. Automate and assert what the test can observe. Leave the human check in the design, never make it a test or a prerequisite for passing, and never fill in a person's verdict yourself.",
                "- If a DECLARED verifiable behavior can only be confirmed by a person, record it as unverified with the explicit `codd: blocked vb=<id> reason=<short_reason>` marker rather than a test that waits for a person's record. Greenfield reports the ID and reason if it is still blocked at the end.",
                "",
            ]
        )

        if e2e_modality == "cli":
            lines.extend(
                [
                    "E2E no-runtime-import contract (release-blocking — this project's e2e modality is CLI/subprocess):",
                    "- E2E tests AND their shared e2e helpers must drive the system the way a real user does: invoke the BUILT/INSTALLED entrypoint as a SUBPROCESS (run the command, then assert on its exit code, stdout, stderr, and the files/artifacts it produces). E2E tests and e2e helpers must NOT import the application/runtime (source) package — no `import <runtime_pkg>` and no `from <runtime_pkg> import ...`, not at module level and not inside a function/fixture body.",
                    "- An in-process helper that DOES import the runtime package (e.g. to call a function directly) is a UNIT/integration helper — put it in the unit test tree, NOT under the e2e helper package. Keep the e2e helper package purely subprocess-driven.",
                    "- If the design declares this e2e-no-runtime-import contract (e.g. an acceptance criterion / governance test asserting no runtime root is imported under the e2e tree), GENERATE that one governance check and then OBEY it everywhere in the e2e tree — do not generate the governance test and then violate it in a helper. Emit exactly ONE governance form per contract, and prefer an AST-based import check (parse the e2e files and inspect their import nodes) over a brittle literal-string/substring scan of the source text.",
                    "",
                ]
            )

    explicit_test_output = any(
        _is_test_authoring_path(path, config)
        for path in spec.output_paths
        if _declared_output_is_file_path(path) or is_glob_decl(path)
    )
    if explicit_test_output or _outputs_may_include_tests(
        spec.expected_outputs or spec.output_paths, config, project_root,
    ):
        lines.extend(_test_writing_guidance(e2e_modality).splitlines())
    elif targets_tests:
        # Preserve the existing test-design guidance for an explicitly source-only task.
        lines.extend(_test_writing_guidance(None).splitlines())

    if _KIND_TEST in assigned_kinds or rederivation is not None:
        add_draft_guidance(
            "- Read the public result as received after transport or conversion. Use logical lines for line "
            "content and exact bytes when specified. Match by role and owning record. A heading can hold a value. "
            "Resolve the effective destination using action-specific overrides of parent defaults. "
            "Do not assume unspecified wording, position or the first match.",
            "- Include setup's own contributions in expected sets and counts. Choose distinguishable inputs "
            "and compare whole fields when an old value can occur inside a new one. After a transition check "
            "what persisted and verify required retention before restoring missing inputs. Keep all specified boundaries and comparisons.",
            "- Observe without changing the calls being measured. Surface observer and worker errors even while waiting. "
            "An action can return before its effect, and another object may emit the notification. Correlate "
            "the event with this operation and prove the effect on the required target. Wait within the original "
            "time limits, then run every original assertion. Preserve failure paths even when fixing timing.",
        )
        if not draft:
            add_draft_guidance(
                "- Derive expectations independently from the design. Fail on missing or ambiguous observations. "
                "Keep whole-output prohibitions over the entire result.",
            )
        if rederivation is not None:
            add_draft_guidance(
                "- Isolate each case's state and confirm observation is active before triggering the operation.",
            )
    if _KIND_TEST in assigned_kinds:
        if draft:
            add_draft_guidance(
                "- Share reading logic only within this assignment when tests need the same observation. "
                "Return actual values and their associations so callers assert directly against expectations "
                "derived independently from the design.",
                "- Keep each subject's channel, nested items, field boundaries, links and counts distinct. "
                "Search relative to the selected item without reselecting its parent, joining adjacent values "
                "or substituting another item's data unless the design requires it.",
                "- Fail on missing or ambiguous required matches and forbidden duplicates. Preserve exact "
                "comparisons where specified.",
                "- The restriction on full scans applies only to checks on specific fields or items. "
                "For whole-output constraints, including prohibitions, check the entire output as designed.",
                "- Verify the actual target state within the original deadline and keep explicit failures. "
                "Never base the number of actions solely on an item count or other proxy.",
            )
        lines.append(
            "- Set up observation before triggering measured work, including in new execution contexts as they "
            "start. Verify readiness before waiting for the same operation's actual completion. "
            "Fail if observation cannot start or is lost. "
            "On failure report observer readiness, target identity and events actually seen. Keep required "
            "waits, timeouts and failures for late or missing completion."
        )
        if e2e_modality == "browser":
            lines.append(
                "- In browser tests and helpers, apply this rule only when observing a browser response. "
                "If a non-streaming response should deliver a complete body, "
                "read the same operation's finite response body in full. "
                "Enforce the original deadline through that read, even after headers arrive, and fail with "
                "the cause if the read is incomplete. Verify bodyless responses, streams, intentional "
                "cancellation and handoff as designed, without failing on an expected interruption. "
                "Keep status and body assertions and the specified measurement boundaries without substituting "
                "another request or reading on the application's behalf."
            )
        if draft:
            add_draft_guidance(
                "- Let helpers and callers select setup per case for permissions, side effects, history, "
                "contention, load and subsequent observations. Satisfy all other preconditions when proving a rejection.",
                "- Compute each reusable immutable input once on demand per run only if supplying it independently "
                "preserves the evidence. When unsure, prepare separately. Keep required uniqueness, "
                "authentication and the measured path per case.",
            )
        lines.extend([
            "- You may reuse only invariant parts of expensive setup when the design permits and cases stay isolated. "
            "Start each case in a clean state, alone and in the full suite. Always clean up, even on failure. Exercise "
            "every case and condition through the real entry point, observe it afresh and never reuse mutable "
            "state, actions under test or their results.",
            "- A test runner may register the same setup separately for each importing file. For a shared "
            "resource that permits only one live instance, register and start it once for all callers or "
            "complete teardown before restarting, even after failure.",
            "",
        ])

    if extra_output_files:
        # A direct output path can name a read-only file, even in first position.
        example_output = next(
            (out for out in declared_deliverables if _declared_output_is_file_path(out)),
            "<relative path matching a declared deliverable>",
        )
    file_block_example = "\n".join([
        f"=== FILE: {example_output} ===",
        f"```{code_fence_language}",
        "# code" if default_extension in {".py", ".rb"} else "// code",
        "```",
    ])
    if test_feedback:
        lines.append(
            "Only changed files are output files. Each FILE block must contain the complete updated file, never a diff."
        )
    output_item = "changed file" if test_feedback else "file"
    add_output_instruction(
        f"Required output format (repeat this block for each {output_item} and output nothing else):\n"
        + file_block_example,
        f"Write the output files to disk. If you can write to disk, {_DISK_PATHS_ONLY} "
        "Only if you cannot write to disk, return each complete file in the FILE block format below, "
        f"one block per {output_item} and nothing else.\n" + file_block_example,
    )
    lines.extend([
        "",
        "ABSOLUTE PROHIBITION: Outputting prose, planning notes, TODO markers, or files outside the requested output paths is a CRITICAL ERROR.",
        "",
        "Design document content:",
        design_reader_text(design_context.content).rstrip(),
    ])

    if spec.dependency_design_nodes:
        lines.extend(["", "Explicit dependency design nodes:"])
        lines.extend(f"- {item}" for item in spec.dependency_design_nodes)

    if impl_steps_context:
        lines.extend(
            [
                "",
                "Implementation steps to follow (LLM-derived, project-approved):",
                impl_steps_context.text.rstrip(),
            ]
        )
        if impl_steps_context.existing_blocks:
            # Shared steps supply context without assigning every file they mention.
            if assigned:
                intro = (
                    "Existing file content (release-blocking — submitting a file replaces it completely. "
                    "Preserve all existing members, methods, exports and behavior outside the required changes):"
                )
            else:
                intro = (
                    "Existing file content (release-blocking — these expected-output paths already exist on "
                    "disk; the file you generate for each one REPLACES it completely, so it must include every "
                    "existing member, method, export, or behavior that should still be present, in addition to "
                    "whatever the steps above ask you to add or change. Never regenerate a shared file down to "
                    "only the newly-requested pieces and silently drop what was already there):"
                )
            lines.extend(["", intro, "", *impl_steps_context.existing_blocks])

    if coding_principles:
        lines.extend(
            [
                "",
                "Project coding principles (treat these as source-of-truth implementation rules):",
                coding_principles.rstrip(),
            ]
        )

    if conventions:
        lines.extend(
            [
                "",
                "Non-negotiable conventions:",
                "- These are release-blocking constraints. The code must embody them explicitly.",
                "- If a convention concerns security, data boundaries, or auth, implement a concrete control rather than only comments.",
            ]
        )
        for index, convention in enumerate(conventions, start=1):
            targets = ", ".join(target for target in convention.get("targets", []) if isinstance(target, str))
            reason = convention.get("reason") or "(no reason provided)"
            lines.append(f"{index}. Targets: {targets or '(no explicit targets)'}")
            lines.append(f"   Reason: {reason}")

    # Reuse the dependency pass even for a task whose output kinds don't
    # warrant test references or call declarations. Keep those rules intact.
    plan = draft_dependencies
    bind_sources = bool(
        impl_steps_context and (impl_steps_context.assigned_sources or (draft and impl_steps_context.source_steps))
        and not _configured_output_path_groups(config)
    )
    if bind_sources and plan is None:
        plan = _DraftDependencies()
    full_prompt_files = None
    if project_root is not None and impl_steps_context and (
        impl_steps_context.cited_design_paths or bind_sources or impl_steps_context.assigned_sources
    ):
        full_prompt_files = {
            project_root / design_context.path,
            *(project_root / document.path for document in dependency_documents),
            *impl_steps_context.existing_files.by_path,
            *(full_document_paths or ()),
        }

    # Show both declared deliverables and direct output files. The reader skips
    # directories without scanning.
    declared_outputs = list(dict.fromkeys([*spec.expected_outputs, *spec.output_paths]))
    existing_context_edits = [] if disk_edits is not None else None
    existing_files_context = (
        _existing_output_files_context(
            project_root, declared_outputs,
            limit=_existing_output_files_prompt_limit(config),
            coverage=existing_output_coverage,
            existing_step_files=impl_steps_context.existing_files if impl_steps_context else None,
            full_prompt_files=full_prompt_files,
            disk_edits=existing_context_edits,
            test_feedback=test_feedback,
            **(
                {"withhold": withhold, "show_in_full": rederivation.is_target}
                if rederivation is not None else {}
            ),
        )
        if project_root is not None and declared_outputs
        else None
    )
    if existing_files_context:
        heading = (
            "Existing files in the output paths:" if extra_output_files
            else "Existing content of this task's declared output files:"
        )
        lines.extend(["", heading])
        if extra_output_files:
            lines.append(
                "- Apply the editing and delivery rules only to declared deliverables. Preserve unrelated content. "
                "Other files are read-only context. Do not edit or submit them."
            )
            add_output_instruction(
                "- Return every declared file in full, even for small changes.",
                "- When you can write to disk, edit every existing declared deliverable in place, even for small changes.",
            )
        elif test_feedback:
            lines.append("- Preserve every existing line outside the repair, including in files you change.")
        else:
            lines.append(
                "- The files below already exist on disk (created by an earlier task, or by a previous attempt at this same task) and this task's job is to EDIT them, not recreate them from scratch."
            )
            add_output_instruction(
                "- Your response for each path shown below MUST still be the COMPLETE, updated file (this harness's file blocks are whole-file, never a diff): keep every existing line that this task does not change, and add only what this task requires.\n"
                "- Do not leave a file below out of your response just because your only change to it is small (e.g. one docstring/comment addition) — a small in-place edit still requires the full file content in your response.",
                "- When you can write to disk, edit each file below in place, even for small changes. "
                "Keep every existing line that this task does not change, and add only what this task requires.",
            )
        lines.append("")
        if disk_edits is not None and existing_context_edits:
            context_start = sum(len(line) + 1 for line in lines)
            disk_edits.extend(
                (context_start + start, context_start + end, replacement)
                for start, end, replacement in existing_context_edits
            )
        lines.append(existing_files_context)

    dependency_artifact_context = (
        _dependency_artifact_files_context(
            project_root, config, dependency_documents, spec, coverage=dependency_coverage,
            full_prompt_files=full_prompt_files,
            draft=plan,
            **({"withhold": withhold} if withhold is not None else {}),
        )
        if project_root is not None
        else None
    )
    reference_offsets = []
    producers = {}
    current = (
        _draft_assignment(project_root, spec, plan, design_context)
        if plan and project_root is not None else None
    )
    sources = {}
    if bind_sources and plan and impl_steps_context and current and project_root is not None:
        sources = _assigned_step_sources(project_root, impl_steps_context, current, plan, config)
        if not impl_steps_context.assigned_sources:
            impl_steps_context.assigned_sources = sources
    if current and draft_dependencies and project_root is not None and assigned_kinds == {_KIND_TEST}:
        consumers, producers = _direct_test_references(project_root, current, config, draft_dependencies)
        # A resolved file absent from the direct artifact blocks may already
        # appear in steps or output context. Only name genuinely missing files.
        missing = []
        for identity, path in producers.items():
            if identity in draft_dependencies.offsets:
                reference_offsets.append(draft_dependencies.offsets[identity])
            elif isinstance(identity, Path):
                missing.append(path)
        references = []
        if reference_offsets or missing:
            references.append(
                "- Verify calls against the actual test dependencies or their signatures. If only names or "
                "paths are shown, consult the files where accessible and never guess a call."
            )
        if consumers:
            references.extend([
                "- Within your declared outputs, provide shared observations once for the callers below, "
                "from capture through extraction of the values each needs. Leave their scenario checks to them.",
                "",
                "Test tasks that directly depend on this task (titles for context only, outside your scope):",
                *(f"- {json.dumps(title, ensure_ascii=False)}" for title in consumers),
            ])
        if references:
            additions.append((reference_start, reference_start, "\n".join(references) + "\n"))
        for path in sorted(missing):
            add_draft_guidance(
                "",
                "Direct test dependency (read-only declaration, no artifact shown): "
                f"{json.dumps(path, ensure_ascii=False)}",
            )
    if dependency_artifact_context:
        lines.extend(
            [
                "",
                "Existing content of this task's dependency-produced files (binding import contract):",
                "- The files below were produced by the task(s) this task depends on and ALREADY EXIST on disk — they are the real artifacts, not a summary.",
                "- These dependency files already exist. WHEN YOU IMPORT FROM THEM, bind to their exported symbols, signatures, and module paths VERBATIM — do not re-declare, rename, or invent members not present in them.",
                "- Identifier spellings bind to these producer files; BEHAVIORAL requirements bind to the design documents. If the design demands a distinction these files do not express, follow the DESIGN and let the mismatch surface — do not silently conform to a wrong artifact.",
                "",
            ]
        )
        for offset in reference_offsets:
            add_draft_guidance("Direct test dependency (read-only reference)", offset=offset)
        lines.append(dependency_artifact_context)
        if current and draft_dependencies and project_root is not None:
            # An output or a file already covered by the step context has its
            # own visibility rules. Never supplement it through dependencies.
            output_context = {project_root / name for name in spec.output_paths}
            if impl_steps_context:
                output_context.update(impl_steps_context.existing_files.by_path)
            declarations = _draft_call_declarations(
                project_root, config, current, draft_dependencies, producers, layout_profile,
                output_context=output_context,
            )
            if declarations:
                add_draft_guidance("", declarations)

    lines.extend(["", "Dependency documents:"])
    for document in dependency_documents:
        lines.extend(
            [
                f"--- BEGIN DEPENDENCY {document.path.as_posix()} ({document.node_id}) ---",
                design_reader_text(document.content).rstrip(),
                f"--- END DEPENDENCY {document.path.as_posix()} ---",
                "",
            ]
        )

    if project_root is not None and impl_steps_context and full_prompt_files is not None:
        blocks, extra_sources, incomplete_sources = _cited_step_design_context(
            project_root, impl_steps_context, full_prompt_files, sources,
        )
        if blocks:
            lines.extend(["", "Design documents cited by implementation steps:", *blocks])
        if extra_sources:
            if not blocks:
                add_draft_guidance("", "Design documents cited by implementation steps:")
            add_draft_guidance(*extra_sources)
        if dependency_coverage is not None:
            dependency_coverage.incomplete_step_sources = incomplete_sources

    if design_md_content:
        lines.extend(
            [
                "DESIGN.md design token context:",
                "- Apply these W3C-style design tokens when generating UI files.",
                design_md_content.rstrip(),
                "",
            ]
        )

    if screen_flow_content:
        route_lines = list(screen_flow_routes or [])
        lines.extend(["--- SCREEN-FLOW (UI ROUTE DEFINITIONS) ---"])
        if route_lines:
            lines.append("This UI work must implement the relevant route(s):")
            for route in route_lines:
                lines.append(f"- {route}")
            lines.append("")
        lines.append(design_prompt_excerpt(screen_flow_content, SCREEN_FLOW_PROMPT_LIMIT).rstrip())
        lines.extend(["--- END SCREEN-FLOW ---", ""])

    if has_ui and _is_wrapper_task(
        spec.design_node, " ".join([*spec.output_paths, design_reader_text(design_context.content)]),
    ):
        lines.extend(
            [
                "--- WRAPPER COMPONENT RULES ---",
                "When generating a UI page wrapper that wraps a form, screen, or route component:",
                "1. Identify the component name from screen-flow.md or design docs. Do not rename it.",
                "2. Wire all callbacks the component requires.",
                "3. Pass required props from router, session, context, or equivalent platform services as needed.",
                "4. Do not generate a thin wrapper that ignores required component props.",
                "--- END WRAPPER RULES ---",
                "",
            ]
        )

    if feedback:
        lines.extend(
            [
                "",
                "--- REVIEW FEEDBACK (from previous implementation attempt) ---",
                "A reviewer found issues with a previous version of this implementation.",
                "You MUST address ALL of the following feedback in this generation:",
            ]
        )
        if disk_feedback is None:
            lines.append(feedback.rstrip())
        else:
            add_output_instruction(feedback.rstrip(), disk_feedback.rstrip())
        lines.extend(["--- END REVIEW FEEDBACK ---", ""])

    prompt = "\n".join(lines).rstrip() + "\n"
    return _apply_prompt_edits(prompt, additions) if draft_edits is None else prompt


def _spec_targets_tests(spec: ImplementSpec, config: dict[str, Any]) -> bool:
    """Whether this implement run generates test artifacts (VB marker guidance)."""
    return is_test_related_implement(
        config, design_node=spec.design_node, output_paths=spec.output_paths
    )


def _outputs_may_include_tests(
    paths: Collection[str], config: dict[str, Any], project_root: Path | None = None,
) -> bool:
    """Only concrete non-test files rule out writing tests in an output scope."""
    from codd.greenfield.pipeline import _declared_output_is_file_path

    return not paths or any(
        _is_test_authoring_path(path, config)
        or not _declared_output_is_file_path(path)
        or (project_root is not None and (project_root / path).is_dir())
        for path in paths
    )


def _assigned_output_kinds(
    outputs: list[str], config: dict[str, Any], feedback_outputs: DeclaredOutputs | None,
) -> set[str]:
    """A draft may own both kinds. A dispatched repair has an explicit recipient."""
    from codd.greenfield.pipeline import _KIND_SOURCE, _KIND_TEST, _classify_declared_output, _is_bare_directory_decl

    if feedback_outputs is not None and feedback_outputs.recipient is not None:
        return {"body": {_KIND_SOURCE}, "test": {_KIND_TEST}}.get(feedback_outputs.recipient, set())

    # Normalize './' in configured roots without treating scaffold directories as authored files.
    test_roots, source_roots = _configured_scan_roots(config)
    kinds = set()
    for path in map(_norm_scan_path, outputs):
        if path.lower().endswith(".md") or _is_bare_directory_decl(path):
            continue
        kind = _classify_declared_output(path, config)
        if kind == _KIND_TEST or _path_under_any_root(path, test_roots):
            kinds.add(_KIND_TEST)
        elif kind == _KIND_SOURCE or _path_under_any_root(path, source_roots):
            kinds.add(_KIND_SOURCE)
        elif not test_roots and _is_test_authoring_path(path, config):
            kinds.add(_KIND_TEST)
    return kinds


def _is_test_authoring_path(path: str, config: dict[str, Any]) -> bool:
    from codd.dag.impact import is_test_path
    from codd.operational_e2e_audit import _has_test_shape

    return not path.lower().endswith(".md") and (
        is_test_path(path)
        or _has_test_shape(path)
        or is_test_related_implement(config, design_node=None, output_paths=[path])
    )


def _capture_reported_output_files(
    project_root: Path, output_paths: list[str], output: str, strict_outputs: DeclaredOutputs | None,
) -> _CapturedFileOutput | None:
    """Read an agent's path list within the declared output scope."""
    text = output.strip()
    if not text or FILE_BLOCK_RE.search(text) or _FENCED_BLOCK_RE.match(text):
        return None

    prefixes = [PurePosixPath(path) for path in output_paths]
    resolved_prefixes = [
        resolved for path in output_paths
        if (resolved := resolve_project_path(project_root, path)) is not None
    ]
    reported_paths = dict.fromkeys(PurePosixPath(line.strip()) for line in text.splitlines() if line.strip())
    payloads: list[tuple[str, str]] = []
    captured_paths: set[Path] = set()
    for path in reported_paths:
        if path.is_absolute() or ".." in path.parts or not any(_path_starts_with(path, p) for p in prefixes):
            continue
        try:
            resolved = resolve_project_path(project_root, path)
            if resolved is None or not any(resolved.is_relative_to(prefix) for prefix in resolved_prefixes):
                continue
            if strict_outputs is not None and not strict_outputs.allows(Path(path)):
                continue
            if not resolved.is_file():
                continue
            content = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            continue
        payloads.append((path.as_posix(), content))
        captured_paths.add(resolved)

    if not payloads:
        return None
    return _CapturedFileOutput(
        output, captured_paths, frozenset(project_root / path for path, _ in payloads), tuple(payloads),
    )


def _split_feedback_claims(output: str) -> tuple[str, list[tuple[str, str]]]:
    """Separate test feedback claim file blocks from the other output."""
    from codd.greenfield.implement_test_feedback import CLAIM_DIRECTORY

    text = output.strip()
    matches = list(FILE_BLOCK_RE.finditer(text))
    kept = [text[:matches[0].start()] if matches else text]
    claims: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        path = PurePosixPath(match["path"].strip())
        if path.parent == PurePosixPath(CLAIM_DIRECTORY):
            claims.append((path.as_posix(), _strip_code_fence(text[match.end():end], destination=path.as_posix())))
        else:
            kept.append(text[match.start():end])
    return "".join(kept), claims


def _write_generated_files(
    *,
    project_root: Path,
    design_context: DesignContext,
    spec: ImplementSpec,
    dependency_documents: list[DependencyDocument],
    language: str,
    raw_output: str,
    syntax_gate: bool = True,
    confusable_check: bool = True,
    root_artifact_patterns: list[str] | tuple[str, ...] | None = None,
    test_root: str | None = None,
    existing_output_coverage: _ExistingOutputCoverage | None = None,
    one_shot_prompt: str | None = None,
    strict_outputs: DeclaredOutputs | None = None,
) -> list[Path]:
    captured = raw_output if isinstance(raw_output, _CapturedFileOutput) else None
    reported_payloads = captured.reported_payloads if captured is not None else ()
    headers = [Path(path) for path, _ in reported_payloads] if reported_payloads else file_block_paths(raw_output)
    if strict_outputs is not None:
        claims: list[tuple[str, str]] = []
        if not reported_payloads:
            remaining, claims = _split_feedback_claims(raw_output)
            if claims:
                raw_output, headers = remaining, file_block_paths(remaining)
        changed = captured.changed_paths if captured is not None else ()
        for path in [*headers, *changed]:
            if not strict_outputs.allows(path):
                raise ValueError(f"write outside declared outputs: {path}")
        for relative_path, content in claims:
            # A file-writing agent writes its claim straight to disk, outside
            # the change capture. Give a returned claim the same place.
            destination = project_root / relative_path
            _ensure_inside_project(project_root, destination, "feedback claim")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
        if not headers:
            from codd.repair.verify_runner import _command_output_tail

            note = _command_output_tail(raw_output, None)
            raise ValueError(f"no file change proposed: {note}")
    protect_requirement_appendix(project_root, headers)
    file_payloads = list(reported_payloads) or _parse_file_payloads(
        raw_output,
        spec.output_paths,
        language,
        root_artifact_patterns=root_artifact_patterns,
        test_root=test_root,
    )
    if strict_outputs is not None:
        for path, _ in file_payloads:
            if not strict_outputs.allows(Path(path)):
                raise ValueError(f"write outside declared outputs: {path}")
    captured_paths = captured.captured_paths if captured is not None else frozenset()
    protect_requirement_appendix(project_root, [*captured_paths, *(Path(path) for path, _ in file_payloads)])
    # Preserve the incomplete-context preflight and its precedence over syntax.
    if existing_output_coverage is not None and existing_output_coverage.incomplete_paths:
        blocked: list[str] = []
        for relative_path, _content in file_payloads:
            destination = project_root / relative_path
            _ensure_inside_project(project_root, destination, "generated file")
            resolved = destination.resolve()
            if resolved not in captured_paths and (
                resolved in existing_output_coverage.incomplete_paths
                or _existing_output_file_id(resolved) in existing_output_coverage.incomplete_file_ids
            ):
                blocked.append(relative_path)
        if blocked:
            count_note = (
                "Unreadable files are excluded from the character count. "
                if existing_output_coverage.has_unreadable_files else ""
            )
            raise _IncompleteExistingOutputError(
                f"Refusing whole-file replacements with incomplete existing-file context for: {', '.join(blocked)}. "
                f"Incomplete declared files: {', '.join(existing_output_coverage.incomplete_files)}. "
                f"Declared existing file content: {existing_output_coverage.total_characters} characters "
                f"(limit: {existing_output_coverage.limit} characters). {count_note}"
                "Increase implement.existing_output_files_prompt_limit or use an AI command "
                "that can read and edit files directly on disk."
            )
    output_prefixes = [PurePosixPath(item) for item in spec.output_paths]
    if one_shot_prompt is not None:
        # Check the destinations after parsing and rerooting, before any write.
        rendered_bodies: set[str] | None = None
        for relative_path, _ in file_payloads:
            destination = project_root / relative_path
            _ensure_inside_project(project_root, destination, "generated file")
            if not destination.is_file():
                continue
            is_root_artifact = not any(
                _path_starts_with(PurePosixPath(relative_path), prefix) for prefix in output_prefixes
            )
            if is_root_artifact and _root_artifact_overwrite_blocked(destination, relative_path):
                continue
            try:
                current = destination.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise _UnseenExistingOutputError(repr(relative_path)) from exc
            if current in one_shot_prompt:
                continue
            # Only file context blocks can supply the renderer's trimmed form.
            if rendered_bodies is None:
                rendered_bodies = {match["body"] for match in _PROMPT_FILE_BLOCK_RE.finditer(one_shot_prompt)}
            if current.rstrip() not in rendered_bodies:
                raise _UnseenExistingOutputError(repr(relative_path))
    if syntax_gate or confusable_check:
        # Validate every payload before applying any of the generated output.
        failures: list[tuple[str, str]] = []
        rejected_payloads: dict[str, str] = {}
        confusable_failures: list[tuple[str, str]] = []
        for relative_path, content in file_payloads:
            error = _payload_syntax_error(relative_path, content) if syntax_gate else None
            if error is not None:
                failures.append((relative_path, error))
                rejected_payloads[relative_path] = content
                # A file that does not even parse is the syntax gate's domain;
                # the confusable detector (which tokenizes) would add noise.
                continue
            if confusable_check:
                confusable = _confusable_code_error(relative_path, content, language=language)
                if confusable is not None:
                    confusable_failures.append((relative_path, confusable))
        if failures or confusable_failures:
            raise ImplementSyntaxGateError(
                failures,
                payloads=rejected_payloads,
                confusable_failures=confusable_failures,
            )
    step_snapshots = existing_output_coverage.step_replacement_snapshots if existing_output_coverage is not None else None
    if step_snapshots is not None and step_snapshots.by_path:
        # Reject an already stale batch before writing any of its payloads.
        for relative_path, _ in file_payloads:
            _verify_existing_step_output(project_root, relative_path, step_snapshots, captured_paths)
    traceability_comment = _build_traceability_comment(design_context, spec, dependency_documents)
    generated_paths: list[Path] = []
    # ``StageError`` is lazy-imported (as in ``_create_output_paths``) to avoid the
    # greenfield<->implementer module-load cycle.
    from codd.greenfield.pipeline import StageError

    for relative_path, content in file_payloads:
        destination = project_root / relative_path
        _ensure_inside_project(project_root, destination, "generated file")
        is_root_artifact = not any(
            _path_starts_with(PurePosixPath(relative_path), prefix) for prefix in output_prefixes
        )
        if is_root_artifact and _root_artifact_overwrite_blocked(destination, relative_path):
            import sys

            print(
                f"Warning: kept existing root file {relative_path} "
                "(no codd @generated-by marker; user-authored content wins)",
                file=sys.stderr,
            )
            continue
        # Honest-red path-kind guard for the WRITE site, mirroring the v3.34.1 fix in
        # ``_create_output_paths`` (which guards the DECLARE-time ``mkdir``). The AI
        # payload's destination may collide with an existing on-disk entry of the
        # WRONG KIND: a path already present as a DIRECTORY makes ``write_text`` die
        # on a raw ``IsADirectoryError``; a parent that cannot be created because an
        # ancestor component is itself a FILE makes ``mkdir`` die on a raw
        # ``NotADirectoryError``/``FileExistsError``. Either raw exception escapes the
        # autopilot and crashes the implement stage. Raise a clean ``StageError``
        # (routed into the existing clean-red/regenerate path) naming the task and
        # path instead. Path-KIND only: no language/framework knowledge.
        if destination.is_dir():
            raise StageError(
                f"task {spec.task_id}: generated file {relative_path} exists on disk "
                "as a DIRECTORY — path-kind collision"
            )
        blocking_ancestor = _blocking_file_ancestor(destination, project_root)
        if blocking_ancestor is not None:
            raise StageError(
                f"task {spec.task_id}: generated file {relative_path} cannot be written "
                f"— ancestor {blocking_ancestor.relative_to(project_root).as_posix()} "
                "exists on disk as a FILE — path-kind collision"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The stale-content check above runs once, before any write. Repeating it
        # here would measure a later block against content this batch just wrote
        # (the same path twice, or another name for the same file) and stop with
        # the batch half-written.
        destination.write_text(_prepend_traceability_comment(relative_path, traceability_comment, content), encoding="utf-8")
        generated_paths.append(destination)
    return generated_paths


def _verify_existing_step_output(
    project_root: Path, relative_path: str, step_snapshots: _ExistingStepFiles, captured_paths: frozenset[Path],
) -> None:
    destination = project_root / relative_path
    resolved = destination.resolve()
    if resolved in captured_paths:
        return
    snapshot = step_snapshots.find(destination, resolved, _existing_output_file_id(resolved))
    if snapshot is None:
        return
    _ensure_inside_project(project_root, resolved, "generated file")
    try:
        if resolved.is_file() and hashlib.sha256(resolved.read_bytes()).digest() == snapshot.digest:
            return
    except OSError:
        pass
    from codd.cli import CoddCLIError

    raise CoddCLIError(
        f"Existing file content changed after the implementation prompt was prepared: {relative_path}. "
        "Rerun codd implement to use the current file content."
    )


def _blocking_file_ancestor(destination: Path, project_root: Path) -> Path | None:
    """The nearest EXISTING ancestor of ``destination`` that is on disk as a FILE
    (not a directory), which makes ``destination.parent.mkdir(parents=True)`` die on
    a raw ``NotADirectoryError``/``FileExistsError``. Returns ``None`` when the parent
    directory can be created cleanly. Path-KIND only — walks the parent chain up to
    (but not past) ``project_root``, whose existence as a directory is a precondition.
    """
    root = project_root.resolve(strict=False)
    for ancestor in destination.parents:
        if ancestor.resolve(strict=False) == root:
            break
        if ancestor.exists() and not ancestor.is_dir():
            return ancestor
    return None


def _root_artifact_patterns_from_config(config: dict[str, Any]) -> list[str]:
    """``implement.root_artifact_patterns`` — defaults shipped in defaults.yaml.

    An explicit project list replaces the defaults entirely (empty list = the
    allowlist is off and every out-of-scope path is dropped, the pre-FX2
    behavior).
    """
    section = config.get("implement")
    if isinstance(section, dict) and isinstance(section.get("root_artifact_patterns"), list):
        return [str(item).strip() for item in section["root_artifact_patterns"] if str(item).strip()]
    return list(DEFAULT_ROOT_ARTIFACT_PATTERNS)


def _root_artifact_overwrite_blocked(destination: Path, relative_path: str) -> bool:
    """User-authored repo-root files win over AI-emitted root artifacts.

    A root-destined payload may only overwrite a file the implementer itself
    generated (recognized by the ``@generated-by: codd implement`` traceability
    marker). Formats codd cannot mark (no comment prefix registered — YAML,
    JSON, TOML, suffix-less files) keep the implementer's normal overwrite
    semantics so repeated runs converge on the latest generation.
    """
    if not destination.exists():
        return False
    if COMMENT_PREFIX_BY_SUFFIX.get(PurePosixPath(relative_path).suffix.lower()) is None:
        return False
    try:
        existing = destination.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True
    return "@generated-by: codd implement" not in existing


def _root_artifact_destination(
    path: PurePosixPath,
    output_prefixes: list[PurePosixPath],
    patterns: list[str] | tuple[str, ...],
) -> PurePosixPath | None:
    """Resolve the repo-root destination for a root-destined artifact path.

    Two accepted shapes (both deterministic, no LLM judgement):
      1. The AI emitted the repo-root path directly (``.github/workflows/ci.yml``).
      2. The AI obeyed the "stay under the output paths" instruction and nested
         the artifact under an output prefix (``src/.github/workflows/ci.yml``);
         stripping that prefix yields a pattern match, so the artifact is
         rerooted to where it actually functions.
    Returns ``None`` when the path is not a root artifact.
    """
    if not patterns:
        return None
    if _matches_root_artifact_pattern(path, patterns):
        return path
    for prefix in output_prefixes:
        if len(path.parts) > len(prefix.parts) and _path_starts_with(path, prefix):
            tail = PurePosixPath(*path.parts[len(prefix.parts):])
            if _matches_root_artifact_pattern(tail, patterns):
                return tail
    return None


def _matches_root_artifact_pattern(path: PurePosixPath, patterns: list[str] | tuple[str, ...]) -> bool:
    from fnmatch import fnmatchcase

    for pattern in patterns:
        text = str(pattern).strip()
        if not text:
            continue
        if text.endswith("/**"):
            prefix_parts = PurePosixPath(text[:-3]).parts
            if prefix_parts and len(path.parts) > len(prefix_parts) and tuple(path.parts[: len(prefix_parts)]) == prefix_parts:
                return True
            continue
        pattern_parts = PurePosixPath(text).parts
        if len(path.parts) == len(pattern_parts) and all(
            fnmatchcase(part, pattern_part)
            for part, pattern_part in zip(path.parts, pattern_parts)
        ):
            return True
    return False


def _reroot_bare_basename(
    path: PurePosixPath, output_prefixes: list[PurePosixPath]
) -> PurePosixPath | None:
    """Reroot a bare-basename file block under the single configured output dir.

    A text-out CLI (codex, and any other ``=== FILE: ===``-emitting model) names
    the file from the design's logical module (e.g. ``module:task_model`` →
    ``task_model.py``) and intermittently omits the configured source prefix —
    emitting ``task_model.py`` instead of ``src/task_model.py``. The block is
    well-formed and the content is real; dropping it as "outside output paths"
    discards genuine output and surfaces as the misleading "produced 0 generated
    files" error (the 2026-06-13 cross-CLI greenfield dogfood: codex emitted the
    correct files under bare names and every block was skipped).

    Conservative by construction so it captures only what the model genuinely
    meant for the output directory and never silently relocates a deliberately
    different path:

    * Only a **bare basename** (a single path component, e.g. ``task_model.py``)
      is rerooted. A multi-component path the model chose on purpose — a sibling
      tree (``src/other/service.py``), a different top-level dir (``tests/x.py``,
      ``lib/y.py``) — is NOT rerooted and stays dropped, preserving the
      out-of-scope skip semantics.
    * Only when exactly **one** output prefix is configured (the dominant
      implement-task case: a single source root such as ``src/``). With multiple
      output paths the target is ambiguous, so the bare name stays dropped.

    Returns the rerooted ``<prefix>/<basename>`` path, or ``None`` when no
    rerooting applies (caller then keeps the existing skip behavior). Fabricates
    nothing — it only relocates a path the model already emitted with content.
    """
    if len(output_prefixes) != 1:
        return None
    if len(path.parts) != 1:
        return None
    prefix = output_prefixes[0]
    if not prefix.parts:
        return None
    return prefix / path


def _rekey_test_shape_to_test_root(
    path: PurePosixPath,
    *,
    test_root: str,
    test_root_in_scope: bool,
    header_paths: set[str],
    accepted: list[str],
) -> PurePosixPath | None:
    """B2 — replant a MISPLACED test-shaped payload under the harness-owned test root.

    The fence-side backstop for a model that, despite the placement contract, still
    emits a test file OUTSIDE every output prefix (the JS greenfield's
    ``test/errors.test.js`` while the harness owns ``tests/``). Called ONLY from the
    drop branch of :func:`_parse_file_payloads`, AFTER :func:`_reroot_bare_basename`
    declined — so it strictly REPLACES a certain-drop (a confirmed hard fail
    downstream), never widens acceptance for anything already inside a prefix.

    Fires only when ALL hold:

    * a test root is owned AND this task's fence reaches under it
      (``test_root_in_scope`` — some output prefix is at/under the test root, so the
      task genuinely targets it);
    * the payload is test-SHAPED (:func:`_has_test_shape`) — a source file that
      merely landed off-fence is left to drop, unchanged;
    * the re-key target (leading segment stripped, replanted under the test root)
      does NOT collide with another payload's header OR an already-accepted payload
      — a collision keeps the drop, so a model that emitted BOTH ``test/x`` and
      ``tests/x`` stays deterministic (the in-root file wins, the dup drops).

    Returns the re-keyed path, or ``None`` to keep the existing drop behavior.
    Re-keying to the OWNED root — not accepting in place — is the only correct
    acceptance: ``_produced_kinds`` counts a test-shaped file as kind 'test'
    wherever it sits, so an in-place accept would green the kind gate for a file the
    verify runner never executes (anti-false-green).
    """
    if not test_root_in_scope or not test_root:
        return None

    from codd.operational_e2e_audit import _has_test_shape

    if not _has_test_shape(path.as_posix()):
        return None
    target = _replant_under_test_root(path.parts, test_root)
    target_posix = target.as_posix()
    if target_posix in header_paths or target_posix in set(accepted):
        return None
    return target


def _has_unbalanced_braces(content: str) -> bool:
    """Cheap, language-agnostic truncation signal for a guessed-path payload.

    Tracks running ``{``/``}`` nesting across ``content``: a dip below zero,
    or a nonzero total at the end, means some ``}`` closes a ``{`` that isn't
    there. Deliberately naive — it does not skip braces inside string or
    comment literals, because doing so would need a per-language lexer, the
    exact complexity :func:`_payload_syntax_error` already opts out of for
    these same extensions (TypeScript/JavaScript/Go/C++/...). That coarseness
    is fine here because callers scope this check to only the two "guessed
    the path myself" branches in :func:`_parse_file_payloads` (the no-marker
    fallback and the bare-basename reroot) — paths already flagged risky
    because the AI failed to follow the explicit ``=== FILE: ... ===``
    protocol — never the normal, explicitly-pathed payload a stray brace
    inside a string literal could otherwise false-positive.

    A genuinely complete file's brace nesting never dips negative and always
    ends balanced; a truncated mid-file fragment reliably violates one of the
    two. Both confirmed incidents this closes — javascript
    ``tests/index.js`` and cpp_v2 ``index.cpp`` (2026-07-02/03 Top-6
    greenfield dogfood) — were tail fragments of a DIFFERENT file, missing
    their opening context, caught by exactly this check.
    """
    balance = 0
    for char in content:
        if char == "{":
            balance += 1
        elif char == "}":
            balance -= 1
            if balance < 0:
                return True
    return balance != 0


def _parse_file_payloads(
    raw_output: str,
    output_paths: list[str],
    language: str,
    *,
    root_artifact_patterns: list[str] | tuple[str, ...] | None = None,
    test_root: str | None = None,
) -> list[tuple[str, str]]:
    cleaned_output = raw_output.strip()
    output_prefixes = [PurePosixPath(item) for item in output_paths]
    root_patterns = list(root_artifact_patterns or ())
    matches = list(FILE_BLOCK_RE.finditer(cleaned_output))
    # B2 — fence-side re-key backstop. When the harness OWNS a test root and this
    # task's fence actually reaches under it (some output prefix is at/under the
    # test root), a test-shaped payload that lands OUTSIDE every output prefix is
    # replanted under the owned test root instead of being dropped — the ONLY
    # correct acceptance (an in-place accept would false-green the kind gate:
    # ``_produced_kinds`` counts a test-shaped file as kind 'test' wherever it
    # sits, so accepting ``test/x.test.js`` in place greens a file the runner never
    # executes). Gated tightly (see the drop branch below); never widens acceptance
    # for anything already inside a prefix and never touches a non-test payload.
    test_root_norm = _norm_scan_path(test_root) if test_root else ""
    test_root_prefix = PurePosixPath(test_root_norm) if test_root_norm and test_root_norm != "." else None
    test_root_in_scope = test_root_prefix is not None and any(
        _path_starts_with(prefix, test_root_prefix) for prefix in output_prefixes
    )
    header_paths = {
        PurePosixPath(match.group("path").strip()).as_posix()
        for match in matches
        if match.group("path").strip()
    }
    if not matches:
        # No `=== FILE: ... ===` header anywhere in the response. Only trust
        # this as "the AI emitted one file's content directly" when the output
        # is at least a single complete, well-formed code fence — i.e. the
        # model got the fallback-acceptable shorthand right, even if it skipped
        # the FILE header (see test_implement_fallback_uses_rust_extension).
        # Output that is neither a FILE block NOR a complete fence is
        # indistinguishable from a garbled/truncated response, and blindly
        # writing it to disk as "index.<ext>" (with a full traceability header)
        # is exactly how a duplicated tail fragment of a DIFFERENT file — sliced
        # mid-token — became a real, misleading file in the wild (2026-06-30
        # java_v2 greenfield dogfood: a mangled retry's leftover pom.xml tail
        # was written as a bogus repo-root index.java). Raising here routes
        # through the same ValueError -> NoUsableGeneratedFiles retry path as
        # the "matches found but all invalid" branch below, instead of
        # guessing.
        fallback_content = _strip_code_fence(cleaned_output).strip()
        if not fallback_content:
            raise ValueError("AI command returned empty implementation output")
        if not _FENCED_BLOCK_RE.match(cleaned_output):
            raise ValueError(
                "AI command returned output with no '=== FILE: ... ===' marker "
                "and no complete code fence to fall back to "
                f"({len(cleaned_output)} unstructured chars); treating the "
                "response as unparseable rather than guessing it is one file"
            )
        extension = _default_generated_extension(language, fallback_content)
        if _has_unbalanced_braces(fallback_content):
            # Fence-shaped but not file-shaped: a single well-formed fence can
            # still wrap a truncated mid-file fragment (the JS tests/index.js
            # incident — see _has_unbalanced_braces). Same retry path as the
            # empty/unfenced cases above rather than guessing a filename for it.
            raise ValueError(
                "AI command returned a single fenced block with no "
                "'=== FILE: ... ===' marker, but its brace nesting is "
                "unbalanced — indicating a truncated or garbled fragment "
                "rather than a complete file; refusing to guess a filename "
                f"for it ({len(fallback_content)} chars)"
            )
        return [(f"{output_paths[0]}/index{extension}", fallback_content.rstrip() + "\n")]

    payloads: list[tuple[str, str]] = []
    skipped: list[str] = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(cleaned_output)
        block = cleaned_output[start:end].strip()
        path_text = match.group("path").strip()
        path = PurePosixPath(path_text)
        if path.is_absolute() or ".." in path.parts:
            skipped.append(f"{path_text!r}: path traversal")
            continue
        # A bare, single-component header (e.g. "index.js") carries no
        # directory qualification from the AI at all — whether it ends up
        # rerooted via _reroot_bare_basename (multiple prefixes configured)
        # or already "matches" trivially because a single "." output prefix
        # has no parts to compare against, it is the same weak signal: the
        # model didn't tell us where this belongs. Checked on the path AS THE
        # AI WROTE IT, before any of the resolution branches below mutate it.
        is_bare_basename = len(path.parts) == 1
        root_destination = _root_artifact_destination(path, output_prefixes, root_patterns)
        if root_destination is not None:
            path = root_destination
        elif not any(_path_starts_with(path, prefix) for prefix in output_prefixes):
            rerooted = _reroot_bare_basename(path, output_prefixes)
            if rerooted is not None:
                path = rerooted
            else:
                rekeyed = _rekey_test_shape_to_test_root(
                    path,
                    test_root=test_root_norm,
                    test_root_in_scope=test_root_in_scope,
                    header_paths=header_paths,
                    accepted=[dest for dest, _ in payloads],
                )
                if rekeyed is not None:
                    print(
                        f"Warning: RE-KEYED misplaced test file {path_text!r} -> "
                        f"{rekeyed.as_posix()!r} — the harness OWNS test root "
                        f"{test_root_norm!r} and the model wrote a test-shaped file "
                        "outside every output path; the output-path fence would DROP "
                        "it, so its declared 'test' deliverable would read as never "
                        "produced. Replanting it under the owned test root (where the "
                        "verify runner actually discovers it) instead of dropping.",
                        file=sys.stderr,
                    )
                    path = rekeyed
                else:
                    skipped.append(f"{path_text!r}: outside output paths {output_paths!r}")
                    continue

        content = _strip_code_fence(block, destination=path_text).strip()
        if not content:
            if _EMPTY_FENCE_BLOCK_RE.match(block):
                # The AI explicitly emitted an empty fenced block: the file is
                # intentionally empty (e.g. a package __init__.py). Write it
                # empty instead of skipping it or leaking literal fences.
                payloads.append((path.as_posix(), ""))
                continue
            skipped.append(f"{path_text!r}: empty content")
            continue
        if root_destination is None and is_bare_basename and _has_unbalanced_braces(content):
            # A recognized root artifact (package.json, Dockerfile, ...) is a
            # deliberate, well-known name, not a guess — excluded via the
            # root_destination check. Everything else that arrived with no
            # directory qualification gets the same scrutiny as the no-marker
            # fallback above (the cpp_v2 index.cpp incident: a truncated tail
            # fragment of a different file, headered as a bare "index.cpp"
            # under a single "." output prefix, written with zero content
            # validation because a bare name trivially "starts with" a
            # zero-part prefix and never even reaches _reroot_bare_basename).
            skipped.append(
                f"{path_text!r}: resolved to {path.as_posix()!r} but its brace "
                "nesting is unbalanced, indicating a truncated or garbled "
                "fragment rather than a complete file"
            )
            continue
        payloads.append((path.as_posix(), content.rstrip() + "\n"))

    if skipped:
        for reason in skipped:
            print(f"Warning: skipped generated file - {reason}", file=sys.stderr)

    if not payloads:
        raise ValueError(
            f"AI produced {len(matches)} file block(s) but all were invalid: {'; '.join(skipped)}"
        )

    return payloads


def _path_starts_with(path: PurePosixPath, prefix: PurePosixPath) -> bool:
    return tuple(path.parts[: len(prefix.parts)]) == prefix.parts


def _build_traceability_comment(
    design_context: DesignContext,
    spec: ImplementSpec,
    dependency_documents: list[DependencyDocument],
) -> str:
    lines = [
        "@generated-by: codd implement",
        f"@generated-from: {design_context.path.as_posix()} ({design_context.node_id})",
        f"@design-node: {spec.design_node}",
        f"@output-paths: {', '.join(spec.output_paths)}",
    ]
    for document in dependency_documents:
        lines.append(f"@generated-from: {document.path.as_posix()} ({document.node_id})")
    return "\n".join(lines)


def _prepend_traceability_comment(relative_path: str, comment_block: str, content: str) -> str:
    prefix = COMMENT_PREFIX_BY_SUFFIX.get(PurePosixPath(relative_path).suffix.lower())
    if prefix is None:
        return content

    formatted_comment = "\n".join(f"{prefix} {line}" for line in comment_block.splitlines())
    marker = f"{prefix} @generated-by: codd implement"

    # A shebang (`#!...`) is only valid on the FIRST line of a file (e.g. a Node
    # bin entry `#!/usr/bin/env node`, a Python script, a shell script). If the
    # generated content opens with one, the provenance banner must go AFTER it so
    # the shebang stays on line 1 — otherwise tools like `tsc` reject it
    # (TS18026: '#!' can only be used at the start of a file). We only treat the
    # shebang as line 1 when it is *literally* first (no leading blank lines);
    # if the model emitted content before it, we cannot make it valid and fall
    # back to the default top-of-file banner.
    if content.startswith("#!"):
        newline_index = content.find("\n")
        if newline_index == -1:
            shebang_line, rest = content, ""
        else:
            shebang_line, rest = content[:newline_index], content[newline_index + 1 :]
        # Idempotency: if the banner already sits directly after the shebang,
        # leave the file untouched (re-running implement must not duplicate it).
        if rest.lstrip().startswith(marker):
            return content
        body = rest.lstrip()
        if body:
            return f"{shebang_line}\n{formatted_comment}\n\n{body}"
        return f"{shebang_line}\n{formatted_comment}\n"

    stripped_content = content.lstrip()
    if stripped_content.startswith(marker):
        return content
    return f"{formatted_comment}\n\n{stripped_content}"


def _strip_code_fence(block: str, *, destination: str | None = None) -> str:
    """Unwrap a markdown code fence around an AI-produced file payload.

    ``destination`` is the relative path the payload will be written to; it
    only gates the *orphan-line* cleanup below — content destined for markdown
    files (where fence lines are legitimate) is never orphan-stripped. A
    ``None`` destination is treated as non-markdown (the fallback payload path
    never targets markdown files).
    """
    stripped = block.strip()
    # An EMPTY fenced block (``` lang? NEWLINE ```), optionally with blank
    # lines between the fences, means "this file is intentionally empty".
    # The old wrapper regex required a body line, so the literal fences leaked
    # to disk verbatim (observed: __init__.py files written as ```python\n```,
    # an immediate SyntaxError).
    if _EMPTY_FENCE_BLOCK_RE.match(stripped):
        return ""
    # Non-greedy `.*?` captures up to the FIRST closing fence; any trailing
    # prose/markdown after the fence is discarded (Issue #22, v-kato).
    # Drop the `$` end-of-string anchor so the match still wins when the
    # LLM ignored the "no commentary" instruction and appended explanations.
    # `\s*\n` after the language tag tolerates trailing spaces and CRLF.
    fenced = _FENCED_BLOCK_RE.match(stripped)
    if fenced:
        stripped = fenced.group("body")
    if destination is not None and PurePosixPath(destination).suffix.lower() in _MARKDOWN_SUFFIXES:
        return stripped
    return _strip_orphan_fence_lines(stripped)


_MARKDOWN_SUFFIXES = {".md", ".markdown"}
# A single complete fenced block starting at position 0: opening ```lang?,
# a body, and a closing ```. Shared by `_strip_code_fence` (which tolerates
# trailing prose after the closing fence) and `_parse_file_payloads`'s
# no-FILE-header fallback gate (which uses the match/no-match verdict itself
# to decide whether unheadered output is trustworthy enough to accept as one
# implicit file, rather than silently guessing on unstructured text).
_FENCED_BLOCK_RE = re.compile(r"^```(?:[a-zA-Z0-9_+-]+)?\s*\n(?P<body>.*?)\r?\n```", re.DOTALL)
_EMPTY_FENCE_BLOCK_RE = re.compile(r"^```[a-zA-Z0-9_+-]*[ \t]*(?:\r?\n\s*)?```$")
# A fence OPENER line (optional language tag) and a bare closing fence line.
_ORPHAN_OPEN_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_+-]*[ \t]*\r?$")
_ORPHAN_CLOSE_FENCE_RE = re.compile(r"^```[ \t]*\r?$")


def _strip_orphan_fence_lines(content: str) -> str:
    """Drop a LEADING orphan fence opener and/or a TRAILING lone ``` line.

    Covers half-wrapped payloads (opening fence without a closing one, or the
    reverse) that the full-wrapper regex cannot match. Only the first and last
    non-blank lines are considered — fence lines in the MIDDLE of the content
    (e.g. inside a string literal containing markdown) are never touched.
    """
    lines = content.splitlines(keepends=True)
    start, end = 0, len(lines)
    for index in range(len(lines)):
        if not lines[index].strip():
            continue
        if _ORPHAN_OPEN_FENCE_RE.match(lines[index].rstrip("\n")):
            start = index + 1
        break
    for index in range(len(lines) - 1, start - 1, -1):
        if not lines[index].strip():
            continue
        if _ORPHAN_CLOSE_FENCE_RE.match(lines[index].rstrip("\n")):
            end = index
        break
    if start == 0 and end == len(lines):
        return content
    return "".join(lines[start:end])


def _looks_like_tsx(content: str) -> bool:
    return bool(re.search(r"</?[A-Z][A-Za-z0-9]*|return\s*\(\s*<", content))


def _normalize_implementation_language(language: Any) -> str:
    normalized = str(language or "").strip().lower()
    if not normalized:
        return "typescript"
    return LANGUAGE_ALIASES.get(normalized, normalized)


def _implementation_language_extensions(language: Any) -> tuple[str, ...]:
    normalized = _normalize_implementation_language(language)
    return LANGUAGE_EXT_MAP.get(normalized, LANGUAGE_EXT_MAP["typescript"])


#: Registry DATA (Contract Kernel Cut Condition A — implementer.py): the SECOND
#: extension some language families carry is a JSX/UI-COMPONENT variant
#: (TypeScript's ``.tsx``, JavaScript's ``.jsx``) rather than just "another file
#: type" (e.g. C++'s ``.cc``/``.h``). Only a family whose alt extension is a UI
#: variant should route UI-facing work to ``extensions[1]``. This is a
#: language→capability DATA table (the analogue of a profile/registry entry — a
#: declared capability, NOT a core ``language in (...)`` branch); core code asks
#: ``_ui_variant_extension(language) is not None`` (a capability flag), never a
#: language name. Byte-identical to the former ``in {"typescript","javascript"}``
#: guards: those two families are exactly the ones whose ``extensions[1]`` is the
#: UI/JSX variant.
_UI_VARIANT_EXTENSION_BY_LANGUAGE: dict[str, str] = {
    "typescript": ".tsx",
    "javascript": ".jsx",
}


def _ui_variant_extension(language: Any) -> str | None:
    """The language's JSX/UI-component variant extension, or ``None`` (data lookup).

    A capability flag in DATA form: a language family declares whether it has a
    dedicated UI-component extension (``.tsx``/``.jsx``). ``None`` means the
    family has no UI variant (its ``extensions[1]``, if any, is just another file
    type), so UI-facing routing must NOT use the alternate extension. Replaces
    the former ``language in {"typescript","javascript"}`` dispatch.
    """
    normalized = _normalize_implementation_language(language)
    return _UI_VARIANT_EXTENSION_BY_LANGUAGE.get(normalized)


def _default_generated_extension(language: Any, content: str | None = None) -> str:
    normalized = _normalize_implementation_language(language)
    extensions = _implementation_language_extensions(normalized)
    ui_variant = _ui_variant_extension(normalized)
    if ui_variant is not None and len(extensions) > 1 and content and _looks_like_tsx(content):
        return extensions[1]
    return extensions[0]


def _slug_from_text(text: str) -> str:
    ascii_text = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    ascii_text = re.sub(r"_+", "_", ascii_text)
    return ascii_text


def _ordered_unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered
