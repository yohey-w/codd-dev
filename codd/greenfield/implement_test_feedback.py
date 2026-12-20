"""Bounded test feedback at the end of greenfield implementation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import cache
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from codd.ai_usage import resolve_usage_log
from codd.ansi import strip_ansi
from codd.greenfield.pipeline import (
    EnvironmentProvisionError,
    StageError,
    _declared_output_is_file_path,
    _is_glob_decl,
)
from codd.greenfield.written_files import file_write, record_task_writes, recorded_test_writers
from codd.implementer import COMMENT_PREFIX_BY_SUFFIX, _resolve_design_path
from codd.languages.builtin_adapters import ensure_builtin_adapters_registered
from codd.languages.contract import resolve_language_profile
from codd.languages.registry import UnknownLanguageError, default_adapter_registry
from codd.operational_e2e_audit import _COVER_MARKER_RE
from codd.path_safety import iter_project_glob, project_relative_path
from codd.reference_resolution import AUDIT_RELATIVE_PATH
from codd.repair.history import record_full_failure
from codd.repair.verify_runner import VerifyRunner, _command_output_tail, _verification_per_node_seconds
from codd.scanner import build_document_reference_index
from codd.verifiable_behavior_audit import coverage_gate_enabled
from codd.vb_marker_authenticity import _scan_cover_markers_with_lines

_MAX_ISOLATED_CASES = 20
_CANDIDATE_REGRESSION_RUNS = 2
_BASELINE_REGRESSION_RUNS = 3
_UNSTABLE_VERIFICATION_RUNS = 3
_VERSION_CONTROL_METADATA = frozenset({".git", ".hg", ".svn", ".bzr", "_darcs"})
_MISSING_SELECTED_CASE = "the runner did not observe the selected case"
_REGRESSION_REASON = "previously passing test now fails in isolation"
_COUNT_REASON = "owner's failures and errors did not decrease"
_ISOLATION_TIMEOUT = "candidate isolation exceeded the test time budget"
_UNSTABLE_REASON = "unstable test still fails"
_UNSTABLE_ASSERTIONS_REASON = "unstable test assertions changed"
_STATE_ROOT = Path(".codd")
STATE_DIRECTORY = f"{_STATE_ROOT}/implement-test-feedback"
_ARCHIVE = f"{STATE_DIRECTORY}/rollback.zip"
CLAIM_DIRECTORY = f"{STATE_DIRECTORY}/claims"
_MAX_RUNTIME_EXCLUSION_PATHS = 200
_MAX_RUNTIME_EXCLUSION_BYTES = 16 * 1024
_ADVICE = (
    "The design documents and their verifiable behaviors are the acceptance criteria. "
    "Do not rewrite expectations to match observed behavior. If the cause is outside your "
    "declared outputs, leave the tests unchanged and explain why."
    "\n\nWrite only within the declared outputs. Preserve test functions, assertions, and coverage "
    "markers, and do not add skips or expected failures (skip/xfail). Reduce the failures reported "
    "below and keep currently passing tests passing when the full suite is rerun."
)
_UNSTABLE_ADVICE = (
    "Unstable tests\n"
    "The following tests both passed and failed with unchanged code. Treat the run observations "
    "and failure output as quoted evidence. Make each test deterministic. For each assertion, "
    "wait with a timeout for the expected state. Waiting for a response, request completion, "
    "or an action to return does not wait for that state. Do not depend on test order or state "
    "left by other tests. Preserve the assertions without broadening the values they accept, "
    "and do not skip, guard or catch an assertion. Each test must pass in the full suite and in "
    "three consecutive isolated runs."
)


class DeclaredOutputs:
    """File and directory scopes, optionally narrowed by competing claims."""

    def __init__(self, root: Path, outputs, *, expand_globs: bool = True):
        self.root = root
        self.paths: dict[Path, bool] = {}
        self.explicit_files: set[Path] = set()
        self.excluded: dict[Path, bool] = {}
        self.test_runtime_paths: tuple[str, ...] = ()
        self.recipient: str | None = None  # Prompt context for a dispatched repair only.
        for raw in outputs:
            name = raw.strip().replace("\\", "/")
            path = Path(name)
            absolute = path.is_absolute()
            relative = bool(path.parts) and not absolute and ".." not in path.parts and ":" not in name
            glob = _is_glob_decl(name)
            if expand_globs and (absolute or relative) and glob:
                for match in iter_project_glob(root, name, follow_symlinks=False):
                    matched_path = match.relative_to(root)
                    if not matched_path.is_relative_to(_STATE_ROOT) and match.is_file():
                        self.paths[matched_path] = False
                continue
            if not relative or path.is_relative_to(_STATE_ROOT):
                continue
            target = root / path
            if target.resolve() != target:
                continue
            directory = target.is_dir() or (
                not target.exists() and (name.endswith("/") or not _declared_output_is_file_path(name))
            )
            self.paths[path] = directory
            if not directory and not glob and not name.endswith("/"):
                self.explicit_files.add(path)

    def allows(self, path: Path) -> bool:
        if path.is_absolute():
            if not path.is_relative_to(self.root):
                return False
            path = path.relative_to(self.root)
        if ".." in path.parts or (self.root / path).resolve() != self.root / path:
            return False
        return self.matches(path)

    def matches(self, path: Path) -> bool:
        return self._contains(path, self.paths) and not self.excludes(path)

    def exclude_claims(self, other: DeclaredOutputs) -> None:
        for path, directory in other.paths.items():
            self.excluded[path] = directory or self.excluded.get(path, False)

    def excludes(self, path: Path) -> bool:
        return path.is_relative_to(_STATE_ROOT) or self._contains(path, self.excluded)

    @staticmethod
    def _contains(path: Path, paths: dict[Path, bool]) -> bool:
        return path in paths or any(paths.get(parent, False) for parent in path.parents)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(path.as_posix() + ("/" if directory else "")
                     for path, directory in self.paths.items() if not self.excludes(path))


def _traceability_design(root: Path, path: Path, content: bytes) -> str | None:
    prefix = COMMENT_PREFIX_BY_SUFFIX.get(path.suffix.lower())
    if prefix is None:
        return None
    leader = f"{prefix} @".encode()
    lines = BytesIO(content)
    first = lines.readline()
    if first.startswith(b"#!"):
        first = lines.readline()
    while first and not first.strip():
        first = lines.readline()
    if first.strip() != leader + b"generated-by: codd implement":
        return None

    fields = {}
    for line in lines:
        line = line.strip()
        if not line.startswith(leader):
            break
        key, _, value = line[len(leader):].partition(b": ")
        if key in (b"design-node", b"output-paths"):
            if key in fields:
                return None
            fields[key] = value
    try:
        design = fields[b"design-node"].decode().strip()
        scopes = fields[b"output-paths"].decode().split(", ")
    except (KeyError, UnicodeDecodeError):
        return None
    if not design:
        return None
    # Implementation scopes are literal path prefixes. A broad prefix in the
    # banner can vouch for this file only.
    for scope in scopes:
        scope = scope.strip()
        if scope and (root / path).is_relative_to(root / scope):
            return design
    return None


@dataclass(frozen=True)
class _Entry:
    mode: int
    data: bytes = b""


class _Snapshot:
    """Capture project artifacts plus enough metadata to undo direct writes."""

    def __init__(self, root: Path, ignored: tuple[str, ...], environment_paths=()):
        self.root = root
        self.ignored = ignored
        self.environment_paths = tuple(Path(name) for name in environment_paths)
        for path in self.environment_paths:
            if not path.parts or path.is_absolute() or ".." in path.parts:
                raise ValueError(f"invalid feedback environment path: {path}")
        self.archive = root / _ARCHIVE

    def _ignored_path(self, path: Path) -> bool:
        name = path.as_posix()
        return any(
            fnmatchcase(name, pattern)
            or (pattern.endswith("/**") and fnmatchcase(name, pattern[:-3]))
            for pattern in self.ignored
        )

    def _walk(self, pending, excluded=(), *, excluded_targets=None):
        while pending:
            path = pending.pop()
            rel = path.relative_to(self.root)
            name = rel.as_posix()
            if rel.name in _VERSION_CONTROL_METADATA:
                continue
            if rel in excluded or self._ignored_path(rel):
                if excluded_targets is not None and path.is_symlink():
                    self._protect_runtime_target(rel, excluded_targets)
                continue
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            yield name, path, mode
            if stat.S_ISDIR(mode):
                pending.extend(sorted(path.iterdir(), reverse=True))

    def _protect_runtime_target(self, relative, targets):
        try:
            target = (self.root / relative).resolve().relative_to(self.root)
        except (OSError, RuntimeError, ValueError):
            return
        targets.add(target)

    def _protect_runtime_roots(self, targets):
        for relative in (*self.environment_paths, _STATE_ROOT):
            targets.add(relative)
            self._protect_runtime_target(relative, targets)

    def runtime_exclusions(self) -> set[Path]:
        targets = set()
        self._protect_runtime_roots(targets)
        for _ in self._walk(list(self.root.iterdir()), self.environment_paths, excluded_targets=targets):
            pass
        return targets

    def excludes_runtime_path(self, path: Path, targets: set[Path]) -> bool:
        if not path.parts or path.is_absolute() or ".." in path.parts:
            return True
        if any(path.is_relative_to(target) for target in targets):
            return True
        if any(self._ignored_path(part) for part in (path, *path.parents)):
            return True
        full = self.root / path
        try:
            return full.resolve() != full
        except (OSError, RuntimeError):
            return True

    def capture(self, *, excluded_targets=None) -> dict[str, _Entry]:
        entries: dict[str, _Entry] = {}
        if excluded_targets is not None:
            self._protect_runtime_roots(excluded_targets)
        for rel, path, mode in self._walk(
            list(self.root.iterdir()), self.environment_paths, excluded_targets=excluded_targets,
        ):
            if stat.S_ISLNK(mode):
                entries[rel] = _Entry(mode, os.fsencode(os.readlink(path)))
            elif stat.S_ISREG(mode):
                entries[rel] = _Entry(mode, path.read_bytes())
            else:
                entries[rel] = _Entry(mode)
        return entries

    def _environment_locations(self):
        for relative in self.environment_paths:
            path = self.root / relative
            if path.parent.resolve() != path.parent:
                raise ValueError(f"unsafe feedback environment parent: {relative}")
            yield path

    def environment_fingerprint(self) -> str | None:
        if not self.environment_paths:
            return None
        digest = hashlib.sha256()
        for rel, path, mode in self._walk(list(self._environment_locations())):
            digest.update(json.dumps((rel, mode)).encode())
            if stat.S_ISLNK(mode):
                digest.update(json.dumps(os.readlink(path)).encode())
            elif stat.S_ISREG(mode):
                file_digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        file_digest.update(chunk)
                digest.update(file_digest.digest())
        return digest.hexdigest()

    def environment_changed(self, before: str | None) -> bool:
        try:
            return before is not None and self.environment_fingerprint() != before
        except (OSError, ValueError):
            return True

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return
        if stat.S_ISDIR(mode):
            shutil.rmtree(path)
        else:
            path.unlink()

    def discard_environment(self) -> None:
        for path in self._environment_locations():
            self._remove(path)

    def persist(self, before: dict[str, _Entry], destination: Path) -> None:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
                for path, entry in before.items():
                    info = ZipInfo(path)
                    info.external_attr = entry.mode << 16
                    archive.writestr(info, entry.data, compress_type=ZIP_DEFLATED)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def read(source: Path) -> dict[str, _Entry]:
        with ZipFile(source) as archive:
            for name in archive.namelist():
                path = Path(name)
                if not path.parts or path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"invalid path in the feedback rollback archive: {name!r}")
            return {
                info.filename: _Entry(info.external_attr >> 16, archive.read(info))
                for info in archive.infolist()
            }

    def restore(self, before: dict[str, _Entry], *, current: dict[str, _Entry] | None = None,
                excluded_targets=None) -> None:
        # Older rollback archives may still include repository metadata.
        before = {name: entry for name, entry in before.items()
                  if not _VERSION_CONTROL_METADATA.intersection(Path(name).parts)}
        if current is None:
            current = self.capture(excluded_targets=excluded_targets)
        removed_directories = set()
        for rel, entry in sorted(current.items()):
            original = before.get(rel)
            if original is not None and (
                entry == original or (stat.S_ISDIR(entry.mode) and stat.S_ISDIR(original.mode))
            ):
                continue
            path = self.root / rel
            if removed_directories.intersection(path.parents):
                continue
            # Runtime artifacts are absent from the inventory. They cannot
            # keep a newly created directory or one replacing a file alive.
            self._remove(path)
            if stat.S_ISDIR(entry.mode):
                removed_directories.add(path)
        for rel, entry in sorted(before.items()):
            if current.get(rel) == entry:
                continue
            path = self.root / rel
            if stat.S_ISDIR(entry.mode):
                path.mkdir(exist_ok=True)
            elif stat.S_ISLNK(entry.mode):
                path.symlink_to(os.fsdecode(entry.data))
            elif stat.S_ISREG(entry.mode):
                path.write_bytes(entry.data)
            elif stat.S_ISFIFO(entry.mode):
                os.mkfifo(path)
            if not stat.S_ISLNK(entry.mode):
                path.chmod(stat.S_IMODE(entry.mode))


def _round_archive(snapshot, round_record, attempt=0) -> Path:
    return snapshot.archive.with_name(f"round-{round_record['number']}-{attempt}.zip")


def _round_target(snapshot, round_record) -> dict[str, _Entry]:
    return snapshot.read(_round_archive(snapshot, round_record, round_record.get("kept_attempt", 0)))


def _restore_round_for_provisioning(snapshot, round_record) -> bool:
    if not round_record.get("baseline_saved"):
        return False
    snapshot.restore(_round_target(snapshot, round_record))
    # Recovery must not restore this pre-provisioning target again if the next
    # provisioning pass is interrupted before it can save the new baseline.
    round_record.pop("baseline_saved")
    round_record.pop("kept_attempt", None)
    return True


def _discard_feedback_environment(snapshot, state) -> None:
    snapshot.discard_environment()
    state.get("pending_unstable", {}).clear()


def recover_interrupted_feedback(root, record, echo, checkpoint) -> None:
    state = record["test_feedback"]
    snapshot = _Snapshot(root, tuple(state["ignored"]), state.get("environment_paths", ()))
    for round_record in state["rounds"]:
        if round_record.get("done"):
            continue
        had_baseline = _restore_round_for_provisioning(snapshot, round_record)
        environment_changed = had_baseline and snapshot.environment_changed(round_record.get("environment_before"))
        if environment_changed:
            _discard_feedback_environment(snapshot, state)
        # At the deadline we can still account for completed diagnoses on
        # the unchanged tree. Never reuse them to decide a new return.
        if environment_changed or not round_record.get("isolation_time_exhausted"):
            round_record["screened"].clear()
        for attempt in round_record["attempts"]:
            if attempt["decision"] != "started":
                continue
            if "setup_recheck" in attempt:
                if not environment_changed:
                    continue
                del attempt["setup_recheck"]
            if not had_baseline:
                snapshot.restore(snapshot.read(snapshot.archive))
            if snapshot.environment_changed(attempt.get("environment_before")):
                _discard_feedback_environment(snapshot, state)
            attempt.update(decision="rejected", reason="interrupted; restored before resuming", interrupted=True)
            checkpoint(root)
            snapshot.archive.unlink(missing_ok=True)
            echo(f"[implement test feedback] {attempt['owner']}: {attempt['reason']}")
        if had_baseline:
            checkpoint(root)


@dataclass
class _Suite:
    cases: dict[str, str] = field(default_factory=dict)
    failures: list[dict] = field(default_factory=list)
    unavailable: str | None = None
    timed_out: bool = False
    collection_errors: dict[str, str] = field(default_factory=dict)
    output: str = ""
    run_label: str = ""
    unreported_launch: bool = False
    run_index: int = -1
    stopped: list[str] = field(default_factory=list)
    # A split isolation window belongs to this suite, never to a later run.
    grouped_setup: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    setup_order: list[str] = field(default_factory=list)
    refresh_setup: set[str] = field(default_factory=set)
    deferred: dict[tuple[str, str], list[dict]] = field(default_factory=dict)
    deferred_reproductions: list[dict] = field(default_factory=list)


def _stop_process_group(process) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()
    process.wait()


def _writes(before, after):
    return {rel: after.get(rel) for rel in before.keys() | after.keys()
            if before.get(rel) != after.get(rel)}


def _failure_origins(failure):
    return failure.get("origins") or (failure["origin"],)


def _case_failure_detail(failure: dict) -> str:
    return f"{failure['case']} ({failure['phase']}, {failure['origin']})\n{failure['detail']}"


def _failure_fingerprint(failure):
    if "fingerprint" in failure:
        return failure["fingerprint"]
    shape = _evidence_line_shape(failure["detail"])
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()


def _failure_key(failure):
    return failure["case"], failure["origin"], failure["phase"]


def _observed_setup(observation):
    return observation.get("failure_owner"), observation.get("setup_origin"), observation.get("fingerprint")


def _unstable_checks(attempt):
    # The prompt records only observations available at dispatch. A shared
    # helper recheck also needs the later cases, including after a restart.
    return attempt.get("unstable_checks", attempt.get("unstable_cases", ()))


def _test_claim_key(failure):
    return (failure["case"], failure["file"], frozenset(_failure_origins(failure)),
            failure["phase"], _failure_fingerprint(failure))


_EVIDENCE_VARIABLE = re.compile(
    r"(?P<uuid>\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b)|"
    r"(?P<address>(?<=\bat )0x[0-9a-f]+\b)|"
    r"(?P<hex>\b(?:0x)?[0-9a-f]{8,}\b)|(?P<num>\d{5,})",
    re.IGNORECASE,
)


def _evidence_line_shape(line: str) -> tuple[str, ...]:
    # Alternate literal spans with markers so a literal marker cannot match a substitution.
    spans = []
    end = 0
    for match in _EVIDENCE_VARIABLE.finditer(line):
        spans.extend((line[end:match.start()], f"⟨{match.lastgroup}⟩"))
        end = match.end()
    return (*spans, line[end:])


def _group_evidence_lines(output: str) -> str:
    lines = output.splitlines()
    shapes = [_evidence_line_shape(line) if line.strip() else None for line in lines]
    counts = Counter(shape for shape in shapes if shape is not None)
    grouped = []
    for line, shape in zip(lines, shapes):
        if shape is None:
            grouped.append(line)
        elif count := counts.pop(shape, 0):
            grouped.append(line)
            if count > 1:
                grouped.append(f"[Other lines with the same shape: {count - 1}]")
    return "\n".join(grouped)


def _evidence_reference(saved: tuple[Path, int] | None) -> str:
    if saved is None:
        return "[Full failure evidence could not be saved]"
    path, size = saved
    return f"[Full failure evidence: {path.as_posix()} ({size} bytes)]"


def _captured_test_output(*streams: str | bytes | None) -> str:
    return "\n".join(
        strip_ansi(part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part)
        for part in streams if part
    )


class _Feedback:
    case_timeout: float | None = None

    def __init__(self, pipeline, root, tasks, state, options, config, adapter, test_roots, sources,
                 callable_assertions, *, source_extensions=(), layout_code_roots=(), implement_record=None):
        self.pipeline = pipeline
        self.root = root
        self.tasks = tasks
        self.implement_record = implement_record
        self.state = state
        self.pending_unstable = state.setdefault("pending_unstable", {})
        # Older checkpoints did not establish ownership from the failed run.
        for case, observation in list(self.pending_unstable.items()):
            if "failure_owner" not in observation:
                del self.pending_unstable[case]
        self.options = options
        self.config = config
        self.adapter = adapter
        self.test_roots = test_roots
        self.sources = sources
        self.code_roots = None if layout_code_roots is None else (
            *test_roots, *(Path(path) for path in (*sources, *layout_code_roots)),
        )
        self.source_extensions = tuple(extension.lower() for extension in source_extensions)
        self.callable_assertions = callable_assertions
        self.snapshot = _Snapshot(root, tuple(state["ignored"]), state["environment_paths"])
        self.target: dict[str, _Entry] = {}
        self.environment_dirty = False
        self.outputs: dict[str, DeclaredOutputs] = {}
        self.logs = {AUDIT_RELATIVE_PATH}
        try:
            usage_log = resolve_usage_log(config, root)
        except (OSError, ValueError):
            usage_log = None
        if usage_log is not None and usage_log.is_relative_to(root) and not usage_log.is_dir():
            self.logs.add(usage_log.relative_to(root))

    def round_outputs(self) -> dict[str, DeclaredOutputs]:
        outputs = {task.task_id: DeclaredOutputs(self.root, task.expected_outputs) for task in self.tasks}
        written_claims = self.add_written_file_claims(outputs)
        self.add_provenance_claims(outputs, written_claims)
        for owner, scope in outputs.items():
            for other, claims in outputs.items():
                if other != owner:
                    scope.exclude_claims(claims)
        return outputs

    def add_written_file_claims(self, outputs: dict[str, DeclaredOutputs]) -> set[Path]:
        claims = {}
        writers = recorded_test_writers(
            self.root, self.tasks, self.implement_record or {}, self.config, test_roots=self.test_roots,
            snapshot={rel: entry.data for rel, entry in self.target.items() if stat.S_ISREG(entry.mode)},
        )
        for rel, owner in writers.items():
            path = Path(rel)
            if not outputs[owner].excludes(path) and not any(scope.matches(path) for scope in outputs.values()):
                claims[path] = owner
        for path, owner in claims.items():
            outputs[owner].paths[path] = False
        return set(claims)

    def add_provenance_claims(
        self, outputs: dict[str, DeclaredOutputs], written_claims: set[Path],
    ) -> None:
        explicit_counts = Counter(path for scope in outputs.values() for path in scope.explicit_files)
        banners = []
        for rel, entry in sorted(self.target.items()):
            path = Path(rel)
            if path in written_claims or explicit_counts[path] == 1:
                continue
            if stat.S_ISREG(entry.mode) and (design := _traceability_design(self.root, path, entry.data)):
                banners.append((path, design))
        if not banners:
            return

        index = build_document_reference_index(self.root, self.config)

        @cache
        def resolve(reference: str) -> Path | None:
            try:
                return _resolve_design_path(self.root, self.config, reference, index=index).resolve()
            except FileNotFoundError:
                return None

        by_design = defaultdict(list)
        for task in self.tasks:
            if (design := resolve(task.design_node)) is not None:
                by_design[design].append(task.task_id)
        for path, reference in banners:
            owners = by_design.get(resolve(reference), ())
            if len(owners) == 1 and not outputs[owners[0]].matches(path):
                outputs[owners[0]].paths[path] = False

    def emit(self, message: str) -> None:
        self.pipeline.echo(f"[implement test feedback] {message}")
        self.pipeline._checkpoint(self.root)

    def failure_excerpt(self, output: str, *following: str, priority: str = "") -> str:
        # The following sections already contain excerpts and their file
        # references. Keep those references distinct when bounding the join.
        full = "\n\n".join(filter(None, (output, *following)))
        summary = "\n\n".join(filter(None, (_group_evidence_lines(output), *following)))
        excerpt = _command_output_tail(summary, None)
        if priority and priority not in excerpt[:2000]:
            message = _command_output_tail(priority, None, head_limit=1000, tail_limit=700)
            excerpt = _command_output_tail(f"{message}\n{summary}", None)
        saved = record_full_failure(self.root, self.snapshot.archive.parent, full)
        if excerpt == full.strip():
            return excerpt
        return f"{excerpt}\n{_evidence_reference(saved)}"

    def prepare(self, round_record) -> str | None:
        try:
            self.pipeline._provision_env(self.root)
            invocation = VerifyRunner(self.root, self.config).feedback_test_command(self.config)
            self.case_timeout = _verification_per_node_seconds(self.config)
        except (EnvironmentProvisionError, OSError, ValueError) as exc:
            return f"test environment unavailable: {exc}"
        if invocation is None:
            return "no test command detected"
        self.command, self.cwd, self.env, self.timeout = invocation
        self.display = self.command if isinstance(self.command, str) else shlex.join(self.command)
        try:
            self.target = self.snapshot.capture()
            self.tasks_by_id = {task.task_id: task for task in self.tasks}
            self.declared = {task.task_id: DeclaredOutputs(self.root, task.expected_outputs) for task in self.tasks}
            self.outputs = self.round_outputs()
            environment = self.snapshot.environment_fingerprint()
            if "environment_before" in round_record and environment != round_record["environment_before"]:
                round_record["screened"].clear()
            if self.pending_unstable:
                previous_environment = next(
                    (record["environment_before"] for record in reversed(self.state["rounds"])
                     if "environment_before" in record), None,
                )
                if environment != previous_environment:
                    self.pending_unstable.clear()
            round_record["environment_before"] = environment
            self.snapshot.persist(self.target, _round_archive(self.snapshot, round_record))
        except (OSError, ValueError) as exc:
            return f"cannot snapshot project artifacts: {exc}"
        self.environment_dirty = False
        round_record["baseline_saved"] = True
        self.pipeline._checkpoint(self.root)
        return None

    def _execute_tests(self, case, timeout, started, *, detailed=False, restore=None) -> tuple[_Suite, str]:
        # A case phase running past verify.verification_timeout.per_node_seconds
        # is stopped and reported failed. The cases not yet observed then run in
        # a further launch within the same time budget, from the same artifacts.
        deadline = started + timeout
        result = _Suite()
        shared_stop = None
        while True:
            if result.stopped and restore is not None:
                restore()
            part, output_tail, stopped = self._launch_tests(case, timeout, deadline, set(result.cases), detailed)
            if (shared_stop and stopped and stopped.get("shared_setup")
                    and part.cases.keys() == {stopped["case"]}):
                # The next launch stopped again in shared setup before its first
                # case could start: that setup, not either case, does not finish.
                result.cases.pop(shared_stop, None)
                result.failures = [f for f in result.failures if f["case"] != shared_stop]
                result.stopped.remove(shared_stop)
                result.output = "\n".join(filter(None, (result.output, part.output)))
                result.unavailable = (
                    f"shared test setup did not finish within the per-case limit of {self.case_timeout:g}s "
                    f"(stopped during setup of {shared_stop}, then of {stopped['case']})"
                )
                return result, output_tail
            shared_stop = stopped["case"] if stopped and stopped.get("shared_setup") else None
            observed = part.cases.keys() - result.cases.keys()
            result.cases.update(part.cases)
            result.failures.extend(part.failures)
            result.collection_errors.update(part.collection_errors)
            result.output = "\n".join(filter(None, (result.output, part.output)))
            result.unavailable, result.timed_out = part.unavailable, part.timed_out
            result.unreported_launch |= part.unreported_launch
            result.stopped.extend(part.stopped)
            if part.unavailable or not part.stopped or case is not None:
                return result, output_tail
            if not observed:
                result.unavailable = "test command stopped without observing a new case"
                return result, output_tail

    def _launch_tests(self, case, timeout, deadline, excluded, detailed) -> tuple[_Suite, str, dict | None]:
        shell = isinstance(self.command, str)
        output_tail = ""
        running_case = getattr(self.adapter, "running_case", None)
        watch = running_case if self.case_timeout else None
        running = stopped = None
        try:
            with tempfile.TemporaryDirectory(prefix="codd-test-feedback-") as directory:
                scratch = Path(directory)
                options = {"detailed": True} if detailed else {}
                if excluded:
                    options["excluded"] = excluded
                env = self.adapter.environment(self.env, scratch, self.root, self.sources, case, **options)
                stopped = out = err = None
                with subprocess.Popen(
                    self.adapter.instrument_command(self.command, scratch),
                    cwd=self.cwd, env=env, shell=shell, text=True,
                    errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=os.name == "posix",
                ) as process:
                    try:
                        while True:
                            now = time.monotonic()
                            running = watch(scratch) if watch else None
                            if running and now - running["since"] >= self.case_timeout:
                                stopped = running
                                _stop_process_group(process)
                                break
                            # A case that starts later cannot run past its limit sooner.
                            wait = deadline - now
                            if watch:
                                wait = min(wait, (running["since"] if running else now) + self.case_timeout - now)
                            try:
                                out, err = process.communicate(timeout=max(0.0, wait))
                                break
                            except subprocess.TimeoutExpired as exc:
                                if time.monotonic() >= deadline:
                                    raise
                                # The output read so far, kept if the case is stopped.
                                out, err = exc.stdout, exc.stderr
                    except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
                        running = running_case(scratch) if running_case else None
                        _stop_process_group(process)
                        raise
                output = _captured_test_output(out, err)
                output_tail = _command_output_tail(*(
                    strip_ansi(part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part or "")
                    for part in (out, err)
                ))
                options = {"stopped": stopped, "limit": self.case_timeout} if stopped else {}
                cases, failures, unavailable, collection_errors = self.adapter.read(
                    scratch, process.returncode, output_tail, **options,
                )
                result = _Suite(cases, failures, unavailable, collection_errors=collection_errors, output=output)
                if stopped:
                    result.stopped.append(stopped["case"])
                elif has_unreported_launch := getattr(self.adapter, "has_unreported_launch", None):
                    result.unreported_launch = has_unreported_launch(scratch)
        except subprocess.TimeoutExpired as exc:
            during = f" while running {running['case']}" if running else ""
            result = _Suite(
                unavailable=f"test command exceeded {timeout:g}s{during}", timed_out=True,
                output=_captured_test_output(exc.stdout, exc.stderr),
            )
        except (OSError, ValueError) as exc:
            result = _Suite(unavailable=f"test command unavailable: {exc}")
        return result, output_tail, stopped

    def _restore_run_start(self, target):
        """Return the project to the artifacts a test command starts from."""
        excluded_targets = set() if self.code_roots is not None else None
        self.snapshot.restore(target, excluded_targets=excluded_targets)
        return excluded_targets

    def run_tests(self, round_record, purpose, case=None, timeout=None, *, target=None) -> _Suite:
        # Each command starts with the round baseline and the selected outputs.
        target = self.target if target is None else target
        excluded_targets = self._restore_run_start(target)
        started = time.monotonic()
        self.pipeline.echo(f"[implement test feedback] {purpose}: {self.display}" + (f" [{case}]" if case else ""))
        timeout = self.timeout if timeout is None else timeout
        result, output_tail = self._execute_tests(
            case, timeout, started, restore=lambda: self._restore_run_start(target),
        )
        if self.snapshot.environment_changed(round_record["environment_before"]):
            self.environment_dirty = True
            result.unavailable = "test environment changed during test execution"
        if case and set(result.cases) != {case} and result.unavailable is None:
            result.unavailable = _MISSING_SELECTED_CASE
        if purpose == "isolate":
            round_record["isolated_seconds"] += time.monotonic() - started
        elif purpose == "isolate declined case":
            # Keep the ordinary budget available if new work appears on resume.
            round_record["declined_isolated_seconds"] = (
                round_record.get("declined_isolated_seconds", 0) + time.monotonic() - started
            )
        # Resolve ownership against the artifacts used to start this run.
        self.restore_test_run(target, excluded_targets)
        for failure in result.failures:
            record_full_failure(self.root, self.snapshot.archive.parent, _case_failure_detail(failure))
        event = {
            "purpose": purpose, "command": self.display, "cwd": str(self.cwd),
            "executed_cases": len(result.cases), "failures_and_errors": len(result.failures),
        }
        if case:
            event["case"] = case
        else:
            event["cases"] = result.cases
            event["fingerprints"] = self.fingerprints(result)
        if result.unavailable:
            event["unavailable"] = _command_output_tail(result.unavailable, None)
        if result.unavailable or (result.unreported_launch and result.output):
            # An earlier invocation in a compound command may already have
            # reported cases when a later one fails before it can report any.
            reason = (result.unavailable or "").removesuffix(output_tail).rstrip()
            full = "\n".join(filter(None, (reason, result.output)))
            saved = record_full_failure(self.root, self.snapshot.archive.parent, full)
            key = "unavailable_evidence" if result.unavailable else "unreported_evidence"
            event[key] = _evidence_reference(saved)
        if result.collection_errors:
            event["collection_errors"] = {
                path: self.failure_excerpt(detail) for path, detail in result.collection_errors.items()
            }
        result.run_index = len(round_record["runs"])
        round_record["runs"].append(event)
        result.run_label = f"round {round_record['number']} run {len(round_record['runs'])} ({purpose})"
        summary = f"{purpose}: {len(result.failures)} failure(s)/error(s)"
        if result.stopped:
            event["stopped_cases"] = result.stopped
            summary += f" · stopped after {self.case_timeout:g}s: {', '.join(result.stopped)}"
        if result.unavailable:
            summary += f" · {event['unavailable']}"
        if result.collection_errors:
            summary += f" · collection failed in {', '.join(result.collection_errors)}"
        self.emit(summary)
        return result

    def restore_test_run(self, target, excluded_targets):
        if self.code_roots is None:
            self.snapshot.restore(target)
            return
        current = self.snapshot.capture(excluded_targets=excluded_targets)
        try:
            known = set(self.state.get("test_runtime_paths", ()))
            observed = set()
            code = self.test_tree_paths(current, roots=self.code_roots)
            for rel in current.keys() - known:
                entry = current[rel]
                old = target.get(rel)
                if not stat.S_ISREG(entry.mode) or (old is not None and (
                    not stat.S_ISREG(old.mode) or old.data == entry.data
                )):
                    continue
                path = Path(rel)
                if (not rel.lower().endswith(self.source_extensions) and not DeclaredOutputs._contains(path, code)
                        and not self.snapshot.excludes_runtime_path(path, excluded_targets)):
                    observed.add(rel)
            if observed:
                self.state["test_runtime_paths"] = sorted(known | observed)
                self.pipeline._checkpoint(self.root)
        finally:
            self.snapshot.restore(target, current=current)

    @staticmethod
    def fingerprints(suite):
        by_case = defaultdict(list)
        for failure in suite.failures:
            by_case[failure["case"]].append(_failure_fingerprint(failure))
        return dict(by_case)

    def replay_failure_details(self, round_record, failures) -> list[dict]:
        needs_replay = getattr(self.adapter, "needs_failure_replay", None)
        if needs_replay is None:
            return []

        def signature(failure):
            return failure["phase"], tuple(_failure_origins(failure)), tuple(failure.get("location") or ())

        details = []
        for case in dict.fromkeys(f["case"] for f in failures if needs_replay(f["detail"])):
            timeout = self.timeout - round_record["isolated_seconds"]
            if timeout <= 0:
                break
            excluded_targets = self.snapshot.runtime_exclusions() if self.code_roots is not None else None
            started = time.monotonic()
            try:
                replay, _ = self._execute_tests(case, timeout, started, detailed=True)
            finally:
                self.restore_test_run(self.target, excluded_targets)
                round_record["isolated_seconds"] += time.monotonic() - started
            if (replay.unavailable or replay.unreported_launch or replay.collection_errors
                    or replay.cases != {case: "failed"}):
                continue
            original = [f for f in failures if f["case"] == case]
            observed = Counter(map(signature, replay.failures))
            if Counter(map(signature, original)) != observed:
                continue
            omitted = {signature(f) for f in original if needs_replay(f["detail"])}
            for failure in replay.failures:
                key = signature(failure)
                if key in omitted and observed[key] == 1 and not needs_replay(failure["detail"]):
                    details.append(failure)
        return details

    def in_test_tree(self, path: str) -> bool:
        return bool(path) and any(Path(path).is_relative_to(root) for root in self.test_roots)

    def owner(self, failure) -> str | None:
        origins = _failure_origins(failure)
        if not all(self.in_test_tree(path) for path in (*origins, *failure.get("paths", ()))):
            return None
        owners = set()
        for origin in origins:
            path = Path(origin)
            # Tests can change paths on disk. A captured entry has no symlink
            # ancestors because the snapshot walk never descends through links.
            entry = self.target.get(path.as_posix())
            if entry is not None and stat.S_ISLNK(entry.mode):
                return None
            matches = [
                owner for owner, outputs in self.outputs.items()
                if (outputs.matches(path) if entry is not None else outputs.allows(path))
            ]
            if len(matches) != 1:
                return None
            owners.add(matches[0])
        return next(iter(owners)) if len(owners) == 1 else None

    def body_owners(self, failure, paths):
        file = failure["file"]
        if not self.in_test_tree(file):
            return set()
        test_owners = [owner for owner, scope in self.declared.items() if scope.allows(Path(file))]
        if len(test_owners) != 1:
            return set()
        dependencies = getattr(self.tasks_by_id[test_owners[0]], "dependencies", ())
        owners = set()
        for path in paths:
            absolute = Path(path)
            if absolute.is_absolute():
                if not absolute.is_relative_to(self.root):
                    continue
                absolute = absolute.relative_to(self.root)
            if not absolute.parts or ".." in absolute.parts or self.in_test_tree(absolute.as_posix()):
                continue
            matches = [task_id for task_id, outputs in self.declared.items() if outputs.allows(absolute)]
            if len(matches) == 1 and matches[0] in dependencies:
                owners.add(matches[0])
        return owners

    def has_body_dependency(self, owner):
        return any(
            not self.in_test_tree(path)
            for dependency in getattr(self.tasks_by_id[owner], "dependencies", ()) if dependency in self.declared
            for path in self.declared[dependency].names
        )

    def test_claim_owner(self, failure, path):
        file = failure["file"]
        if not self.in_test_tree(file):
            return None
        claimed = Path(path)
        if claimed.is_absolute() and claimed.is_relative_to(self.root):
            claimed = claimed.relative_to(self.root)
        if claimed != Path(file):
            return None
        # Require both a declaration and the effective write scope, which
        # excludes competing declarations and recorded provenance.
        owner = self.owner({"origin": file})
        if owner is not None and self.declared[owner].allows(claimed):
            return owner
        return None

    def body_groups(self, suite, routes):
        reported = defaultdict(set)
        for route in routes:
            reported[route["case"], route["fingerprint"]].add(route["owner"])
        by_case = defaultdict(list)
        for failure in suite.failures:
            origins = _failure_origins(failure)
            case = failure["case"]
            owners = self.body_owners(failure, origins)
            if len(origins) > 1 and len(owners) == 1:
                owners.clear()
            owners.update(reported.get((case, _failure_fingerprint(failure)), ()))
            by_case[case].append((failure, owners))
        grouped = defaultdict(list)
        for reports in by_case.values():
            owners = set().union(*(owners for _, owners in reports))
            if len(owners) == 1:
                grouped[next(iter(owners))].extend(failure for failure, owners in reports if owners)
        return grouped

    def valid_routes(self, suite, routes):
        if not routes:
            return []
        failures = {(f["case"], _failure_fingerprint(f)): f for f in suite.failures}
        valid = []
        for route in routes:
            failure = failures.get((route["case"], route["fingerprint"]))
            if failure is None:
                continue
            paths = route.get("paths", (*_failure_origins(failure), *failure.get("paths", ())))
            owners = self.body_owners(failure, paths)
            if route["owner"] in owners:
                # Preserve conflicting owners so the case still has to pass
                # the uniqueness check across all of its failure reports.
                valid.extend({**route, "owner": owner} for owner in sorted(owners))
        return valid

    def owner_groups(self, suite):
        grouped = defaultdict(list)
        for failure in suite.failures:
            owner = self.owner(failure)
            if owner is not None:
                grouped[owner].append(failure)
        return sorted(grouped.items(), key=lambda item: (not self.has_helper(item[1]), item[0]))

    def observe_unstable(self, round_record, case, passed, failed) -> None:
        failures = [failure for failure in failed.failures if failure["case"] == case]
        if not failures:
            return
        observation = {
            "case": case, "file": failures[0]["file"],
            "passed_in": passed.run_label, "failed_in": failed.run_label,
            "output": self.failure_excerpt(failed.output or "\n\n".join(f["detail"] for f in failures)),
        }
        round_record.setdefault("unstable_observations", []).append(observation)
        failure_owners = {self.owner(failure) for failure in failures}
        if (len(failure_owners) == 1 and None not in failure_owners
                and self.owner({"origin": observation["file"]}) is not None):
            observation["failure_owner"] = next(iter(failure_owners))
            already_returned = False
            if case in failed.grouped_setup:
                observation["setup_origin"] = failures[0]["origin"]
                observation["fingerprint"] = _failure_fingerprint(failures[0])
                # Later passes still verify an edit to this setup. Once its
                # test owner has made a decision, they do not start another
                # return. Keep interrupted and undelivered cases pending.
                already_returned = any(
                    sent["failed_in"] == failed.run_label and sent["file"] == observation["file"]
                    and _observed_setup(sent) == failed.grouped_setup[case]
                    for attempt in round_record["attempts"]
                    if attempt["decision"] != "started" and not attempt.get("interrupted")
                    for sent in attempt.get("unstable_cases", {}).values()
                )
            if not already_returned and (
                case not in self.pending_unstable or "setup_origin" in self.pending_unstable[case]
            ):
                self.pending_unstable[case] = observation
        self.pipeline._checkpoint(self.root)

    def unstable_groups(self) -> dict[str, dict[str, dict]]:
        grouped = defaultdict(dict)
        for case, observation in self.pending_unstable.items():
            owner = self.owner({"origin": observation["file"]})
            if owner is not None:
                grouped[owner][case] = observation
        return grouped

    def shared_setup_key(self, suite, failure, reports):
        case, origin = failure["case"], failure["origin"]
        if (reports[case] != 1 or suite.cases.get(case) != "failed"
                or failure["phase"] != "setup" or origin == failure["file"]
                or tuple(_failure_origins(failure)) != (origin,)):
            return None
        owner = self.owner(failure)
        if owner is None or not self.declared[owner].allows(Path(origin)):
            return None
        return owner, origin, _failure_fingerprint(failure)

    def shared_setup_repeats(self, suite, failures, window) -> set[str]:
        """Identify repeats only within the owner's original isolation budget."""
        if not any(f["phase"] == "setup" for f in failures):
            return set()
        reports = Counter(f["case"] for f in suite.failures)
        groups = defaultdict(dict)
        for failure in failures:
            if failure["case"] not in window:
                continue
            key = self.shared_setup_key(suite, failure, reports)
            if key and self.owner({"origin": failure["file"]}) is not None:
                groups[key].setdefault(failure["file"], []).append(failure["case"])
        repeats = set()
        for key, files in groups.items():
            if len(files) > 1 and any(len(group) > 1 for group in files.values()):
                for group in files.values():
                    suite.grouped_setup.update(dict.fromkeys(group, key))
                    repeats.update(group[1:])
        return repeats

    def forget_setup_passes(self, suite=None, previous=None):
        pending = {case: obs for case, obs in self.pending_unstable.items() if "setup_origin" in obs}
        if suite is None:
            for case in pending:
                del self.pending_unstable[case]
            return
        # After a rejection or restart, previous passes can be absent from
        # the queue. They affect scheduling only, never today's evidence.
        prior = {obs["case"]: obs for obs in (previous or {}).get("unstable_observations", ())
                 if "setup_origin" in obs}
        if not pending and not prior:
            return
        reports = Counter(f["case"] for f in suite.failures)
        current = {f["case"]: (f["file"], self.shared_setup_key(suite, f, reports))
                   for f in suite.failures if f["case"] in pending or f["case"] in prior}
        for case, obs in prior.items():
            if current.get(case) == (obs["file"], _observed_setup(obs)):
                suite.refresh_setup.add(case)

        for case, obs in pending.items():
            if suite.cases.get(case) != "passed" and current.get(case) != (obs["file"], _observed_setup(obs)):
                del self.pending_unstable[case]

    @staticmethod
    def declined_observations(record, interrupted):
        for attempt in record["attempts"]:
            if not attempt.get("no_changes") or attempt["owner"] in interrupted:
                continue
            for case, obs in attempt.get("unstable_cases", {}).items():
                if obs["case"] == case and obs["passed_in"].endswith("(isolate)"):
                    yield attempt["owner"], case, obs

    def shared_setup_failure(self, record, suite, interrupted, *, resumed=False):
        attempts = record["attempts"]
        if any(a["decision"] == "accepted" for a in attempts):
            return None
        if any(a.get("shared_setup") for r in self.state["rounds"] for a in r["attempts"]):
            return None

        # A restart reruns the suite and screening, but not the owners who
        # already declined to edit. Bind their decisions to fresh evidence.
        fresh = {
            (obs["case"], obs["file"], obs.get("failure_owner")): obs
            for obs in record.get("unstable_observations", ())
            if obs["failed_in"] == suite.run_label and obs["passed_in"].endswith("(isolate)")
        } if resumed else {}
        observations = {}
        for recipient, case, obs in self.declined_observations(record, interrupted):
            current = obs if obs["failed_in"] == suite.run_label else fresh.get(
                (case, obs["file"], obs.get("failure_owner"))
            )
            if current is not None:
                observations[case] = recipient, obs, current
        if not observations:
            return None
        blocked = interrupted | {a["owner"] for a in attempts}
        reports = Counter(f["case"] for f in suite.failures)
        groups = {}
        for failure in suite.failures:
            case = failure["case"]
            if case not in observations or not (key := self.shared_setup_key(suite, failure, reports)):
                continue
            recipient, sent, observation = observations[case]
            owner = key[0]
            if "setup_origin" in sent and key != _observed_setup(sent):
                continue
            if (owner in blocked or observation.get("failure_owner") != owner
                    or failure["file"] != observation["file"]
                    or self.owner({"origin": failure["file"]}) != recipient):
                continue
            _, group = groups.setdefault(key, (failure, {}))
            # Keep the return representative per file when a split window
            # had to refresh several old passes before the owner's turn.
            # All of them still take part in verifying a proposed change.
            if case in suite.refresh_setup and any(o["file"] == observation["file"] for o in group.values()):
                continue
            if len(group) < _MAX_ISOLATED_CASES:
                group[case] = observation
        for (owner, _, _), (example, group) in groups.items():
            if len({o["file"] for o in group.values()}) > 1:
                return owner, example, group
        return None

    def screen(
        self, round_record, owner, suite, failures, limited, *, body=False, defer=False, sole=False,
    ) -> tuple[list[dict], str | None]:
        screened = round_record["screened"]
        isolated_by_owner = round_record.setdefault("isolated_by_owner", {})
        by_case = defaultdict(set)
        for failure in failures:
            by_case[failure["case"]].add((failure["origin"], failure["phase"]))
        # Select the original window before changing the order.
        cases = list(by_case)
        limited.update(cases[_MAX_ISOLATED_CASES:])
        window = cases[:_MAX_ISOLATED_CASES]
        repeats = self.shared_setup_repeats(suite, failures, set(window)) if defer else set()
        if repeats:
            suite.setup_order = list(dict.fromkeys([*self.pending_unstable, *window]))
            # A helper that also owns tests has just one turn. With no
            # distinct failure, other work or claim to advance, keep the
            # original order. Completed passes still reach all test owners.
            if (sole and not self.has_body_dependency(owner)
                    and len({suite.grouped_setup.get(case) for case in window}) == 1
                    and any(self.owner({"origin": f["file"]}) == owner for f in failures
                            if f["case"] in suite.grouped_setup)):
                repeats.clear()
            window.sort(key=lambda case: case in repeats)
        reproduced_for_owner = []
        for case in window:
            # Keep a reproduced failure and the rest of its owner's work in
            # one turn, including when the helper also owns a test file.
            if case in repeats and not reproduced_for_owner:
                suite.deferred[owner, "test"] = [f for f in failures if f["case"] in repeats]
                break
            remaining = self.timeout - round_record["isolated_seconds"]
            if remaining <= 0:
                limited.add(case)
                continue
            signature = by_case[case]
            isolated_by_owner[owner] = isolated_by_owner.get(owner, 0) + 1
            round_record["isolated"] += 1
            isolated = self.run_tests(round_record, "isolate", case, remaining)
            collection_failed = (
                isolated.unavailable == _MISSING_SELECTED_CASE and isolated.collection_errors
            )
            if isolated.unavailable and not collection_failed and (not isolated.timed_out or self.environment_dirty):
                return [], isolated.unavailable
            reproduced = [] if isolated.unavailable else [
                f for f in isolated.failures if (f["origin"], f["phase"]) in signature
            ]
            screened[case] = [
                [list(pair) for pair in sorted(signature)],
                [{**f, "detail": self.failure_excerpt(_case_failure_detail(f))} for f in reproduced],
            ]
            if body and reproduced:
                other_owners = set().union(*(
                    self.body_owners(failure, _failure_origins(failure)) for failure in isolated.failures
                )) - {owner}
                if not other_owners:
                    reproduced_for_owner.extend(isolated.failures)
            elif not body:
                reproduced_for_owner.extend(item for item in reproduced if self.owner(item) == owner)
            if reproduced and "setup_origin" in self.pending_unstable.get(case, {}):
                del self.pending_unstable[case]
            if isolated.cases.get(case) == "passed":
                if not isolated.unavailable:
                    self.observe_unstable(round_record, case, isolated, suite)
                passed = round_record.setdefault("passed_cases", [])
                if case not in passed:
                    passed.append(case)
                    round_record["passed_in_isolation"] += 1
                    self.emit(f"{case} passed in isolation ({round_record['passed_in_isolation']} so far)")
        return reproduced_for_owner, None

    @staticmethod
    def has_helper(failures) -> bool:
        return any(origin != f["file"] for f in failures for origin in _failure_origins(f))

    @staticmethod
    def original_order(suite, observations):
        return {case: observations[case] for case in suite.setup_order if case in observations} | observations

    def displaced_setup_cases(self, record, suite, owner):
        # If a later probe consumed the remainder, a displaced earlier case
        # cannot be checked on the original tree. The owner can still receive
        # the evidence, but its edit cannot complete the usual verification.
        if not suite.setup_order:
            return set()
        last = next((run["case"] for run in reversed(record["runs"]) if run["purpose"] == "isolate"), None)
        earlier = set()
        for case in suite.setup_order:
            if case == last:
                break
            if case in suite.grouped_setup and case not in record["screened"]:
                earlier.add(case)
        return {f["case"] for f in suite.failures
                if f["case"] in earlier and self.owner({"origin": f["file"]}) == owner}

    def candidate_unstable(self, record, suite, owner, unstable, setup_failure):
        # A later pass is evidence for verification, not a retroactive
        # request or a new qualification for the last-round helper return.
        setup = None
        if setup_failure is None:
            recipients = {owner}
        else:
            setup = owner, setup_failure["origin"], _failure_fingerprint(setup_failure)
            # On resume an earlier representative may now fail in a different
            # phase. Its owner's actual decline still covers verification of
            # fresh passes for this setup, even if it cannot qualify the return.
            recipients = {
                recipient for recipient, _, sent in self.declined_observations(record, self.interrupted_owners())
                if setup == _observed_setup(sent) and self.owner({"origin": sent["file"]}) == recipient
            }
            if not recipients and setup_failure["case"] not in suite.grouped_setup:
                return unstable
            recipients.update(self.owner({"origin": obs["file"]}) for obs in unstable.values())
            reports = Counter(f["case"] for f in suite.failures)
        fresh = {
            obs["case"]: obs for obs in record.get("unstable_observations", ())
            if obs["failed_in"] == suite.run_label and obs["passed_in"].endswith("(isolate)")
        }
        checks = {}
        for failure in suite.failures:
            case = failure["case"]
            key = self.shared_setup_key(suite, failure, reports) if setup else suite.grouped_setup.get(case)
            if not key or (setup is not None and key != setup):
                continue
            obs = fresh.get(case)
            if (obs and obs.get("failure_owner") == key[0] and obs["file"] == failure["file"]
                    and self.owner({"origin": obs["file"]}) in recipients):
                checks[case] = obs
        return checks | unstable if setup else self.original_order(suite, unstable | checks)

    def integrity_problem(self, before, after, unstable_files: set[str], *, shared_setup=False) -> str | None:
        for rel in sorted(before.keys() | after.keys()):
            if before.get(rel) == after.get(rel) or (not shared_setup and not self.in_test_tree(rel)):
                continue
            old, new = before.get(rel), after.get(rel)
            old_bytes = old.data if old and stat.S_ISREG(old.mode) else b""
            new_bytes = new.data if new and stat.S_ISREG(new.mode) else b""
            old_metrics, new_metrics = (
                self.adapter.test_metrics(rel, content, callable_assertions=self.callable_assertions)
                for content in (old_bytes, new_bytes)
            )
            if old_metrics is None:
                continue
            old_tests, old_asserts, old_disabled = old_metrics
            new_tests, new_asserts, new_disabled = new_metrics
            old_markers = _markers(rel, old_bytes)
            new_markers = _markers(rel, new_bytes)
            assertions_decreased = new_asserts < old_asserts
            if assertions_decreased and rel in unstable_files:
                preserves_file = getattr(self.adapter, "preserves_file_assertions", None)
                if preserves_file is not None:
                    assertions_decreased = not preserves_file(
                        rel, old_bytes, new_bytes, callable_assertions=self.callable_assertions,
                    )
            if new_tests < old_tests or assertions_decreased or old_markers - new_markers:
                return f"test functions, assertions or coverage markers decreased in {rel}"
            if new_disabled > old_disabled:
                return f"skip/xfail increased in {rel}"
            if shared_setup and old_bytes:
                preserves_file = getattr(self.adapter, "preserves_file_assertions", None)
                if not preserves_file or not preserves_file(
                    rel, old_bytes, new_bytes, callable_assertions=self.callable_assertions, shared_setup=True,
                ):
                    return f"{_UNSTABLE_ASSERTIONS_REASON}: {rel}"
        return None

    def count(self, suite, owner, cases, unstable):
        return sum(
            f["case"] not in unstable and (
                f["case"] in cases or self.owner(f) == owner
                or self.outputs[owner].matches(Path(f["file"])) and bool(f["file"])
            )
            for f in suite.failures
        )

    def scope_problem(self, outputs, before, after) -> str | None:
        outside = [rel for rel, new in _writes(before, after).items() if not self.allowed_change(
            Path(rel), outputs, before.get(rel), new
        )]
        if outside:
            return f"write outside declared outputs: {', '.join(sorted(outside))}"
        return None

    def change_problem(self, before, after, unstable, *, shared_setup=False) -> str | None:
        preserves = getattr(self.adapter, "preserves_case_assertions", None)
        if preserves is not None:
            for case, observation in unstable.items():
                path = observation["file"]
                old, new = before.get(path), after.get(path)
                if not old or not stat.S_ISREG(old.mode) or old == new:
                    continue
                new_bytes = new.data if new and stat.S_ISREG(new.mode) else b""
                if not preserves(path, case, old.data, new_bytes, callable_assertions=self.callable_assertions):
                    return f"{_UNSTABLE_ASSERTIONS_REASON}: {case}"
        unstable_files = {observation["file"] for observation in unstable.values()}
        return self.integrity_problem(before, after, unstable_files, shared_setup=shared_setup)

    def gate_problem(self, round_record, target):
        from codd.greenfield.pipeline import _enforce_stage_coverage_gate

        self.snapshot.restore(target)
        reason = None
        try:
            self.pipeline._enforce_implement_oracle_gate(
                self.root, self.tasks, self.options, verdict_only=True,
                reuse_test_environment=True,
            )
            _enforce_stage_coverage_gate(
                self.root, coverage_gate=True, echo=self.pipeline.echo, rerun=None, rerun_oracle=None,
                authenticity_profile=self.pipeline._resolve_layout_profile(self.root),
            )
        except StageError as exc:
            reason = f"implement gate or coverage audit failed: {exc}"
        if self.snapshot.environment_changed(round_record["environment_before"]):
            self.environment_dirty = True
            return "test environment changed during candidate checks"
        return reason

    def isolate(self, round_record, case, purpose, target, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, _ISOLATION_TIMEOUT
        result = self.run_tests(round_record, purpose, case, remaining, target=target)
        if result.timed_out:
            return None, _ISOLATION_TIMEOUT
        if result.unavailable or result.cases[case] == "skipped":
            return None, f"candidate could not verify {case}"
        return result, None

    @staticmethod
    def body_progress(suite, case, before):
        status = suite.cases.get(case)
        if status == "passed":
            return "fixed"
        after = {_failure_fingerprint(f) for f in suite.failures if f["case"] == case}
        if status == "failed" and before and after and before != after:
            return "progressed"
        return None

    @staticmethod
    def suite_problem(attempt, baseline, observed, candidate=None):
        if observed.unavailable:
            return "candidate suite could not complete"
        if observed.collection_errors.keys() - baseline.collection_errors.keys():
            return "candidate introduced collection errors"
        for case in _unstable_checks(attempt):
            if observed.cases.get(case) != "passed":
                return f"{_UNSTABLE_REASON}: {case}"
        if attempt.get("shared_setup"):
            # A helper can change collection even outside the isolation budget.
            # A suite-only regression can pass every isolated run.
            for case, status in baseline.cases.items():
                outcome = observed.cases.get(case)
                if outcome not in ("passed", "failed") and not (status == outcome == "skipped"):
                    return f"shared setup did not run a previously collected test: {case}"
                if candidate is not None and status == "passed" and candidate[case] == outcome == "failed":
                    return f"previously passing test failed in both full suites: {case}"
        if list(observed.cases.values()).count("skipped") > list(baseline.cases.values()).count("skipped"):
            return "runtime skip/xfail increased"
        return None

    def assess(self, record, attempt, suite, failures, target, isolated_failures):
        owner = attempt["owner"]
        body = attempt["recipient"] == "body"
        unstable = _unstable_checks(attempt)
        before = self.target
        keys = {_failure_key(f) for f in failures}
        case_ids = list(dict.fromkeys(f["case"] for f in failures))
        attempt["before"] = self.count(suite, owner, case_ids, unstable)
        attempt["suite_before"] = len(suite.failures)
        attempt["isolated_before"] = len(failures)
        if reason := self.gate_problem(record, target):
            return reason, None, None

        candidate = self.run_tests(record, "candidate suite", target=target)
        attempt["after"] = self.count(candidate, owner, case_ids, unstable)
        attempt["suite_after"] = len(candidate.failures)
        if reason := self.suite_problem(attempt, suite, candidate):
            return reason, candidate, None
        if not body and failures and attempt["after"] >= attempt["before"]:
            return _COUNT_REASON, candidate, None

        deadline = time.monotonic() + self.timeout
        isolated_after = 0
        progress = []
        for case in case_ids:
            if body and suite.cases.get(case) != "failed":
                return "returned failure no longer reproduces in the baseline suite", candidate, None
            result, problem = self.isolate(record, case, "candidate isolate", target, deadline)
            if problem:
                return problem, candidate, None
            isolated_failures.extend(result.failures)
            if body:
                for observed, original in ((candidate, suite.failures), (result, failures)):
                    fingerprints = {_failure_fingerprint(f) for f in original if f["case"] == case}
                    outcome = self.body_progress(observed, case, fingerprints)
                    if not outcome:
                        return f"failure fingerprint did not advance: {case}", candidate, None
                    progress.append(outcome)
            else:
                isolated_after += sum(_failure_key(f) in keys for f in result.failures)

        for case in unstable:
            for _ in range(_UNSTABLE_VERIFICATION_RUNS):
                result, problem = self.isolate(record, case, "candidate unstable isolate", target, deadline)
                if problem:
                    return problem, candidate, None
                isolated_failures.extend(result.failures)
                if result.cases[case] != "passed":
                    return f"{_UNSTABLE_REASON}: {case}", candidate, None

        reason, regression = self.regression(record, attempt, suite, candidate, before, target, deadline)
        if reason:
            return reason, candidate, regression
        attempt["isolated_after"] = isolated_after
        if not body and failures and isolated_after >= len(failures):
            return "isolated failures and errors did not decrease", candidate, None
        if body:
            attempt["progress"] = "progressed" if "progressed" in progress else "fixed"
        return None, candidate, None

    def regression(self, record, attempt, suite, candidate, before, target, deadline):
        for case, status in suite.cases.items():
            if status != "passed" or candidate.cases.get(case) == "passed":
                continue
            for _ in range(_CANDIDATE_REGRESSION_RUNS):
                result, problem = self.isolate(record, case, "candidate isolate", target, deadline)
                if problem:
                    return problem, None
                if result.cases[case] == "passed":
                    break
            if result.cases[case] == "passed":
                continue
            try:
                for passed in range(_BASELINE_REGRESSION_RUNS):
                    baseline, problem = self.isolate(record, case, "baseline isolate", before, deadline)
                    if problem:
                        return problem, None
                    if baseline.cases[case] != "passed":
                        attempt.setdefault("baseline_failures", []).append({
                            "case": case, "passed": passed, "failed": 1,
                        })
                        self.observe_unstable(record, case, suite, baseline)
                        break
                else:
                    return f"{_REGRESSION_REASON}: {case}", result
            finally:
                self.snapshot.restore(target)
        return None, None

    def reject(self, attempt, reason, candidate, *, suite, scope, regression, isolated_failures):
        attempt.update(decision="rejected", reason=reason, verdict="gate rejected")
        if candidate is not None:
            cases = {f["case"] for f in attempt["returned_failures"]} | set(_unstable_checks(attempt))
            sections = defaultdict(dict)
            for failure in (*candidate.failures, *isolated_failures):
                if failure["case"] in cases:
                    sections[failure["case"]][_case_failure_detail(failure)] = None
            if sections:
                details = {case: "\n\n".join(lines) for case, lines in sections.items()}
                detail = "\n\n".join(details.values())
                attempt["candidate_failure"] = self.failure_excerpt(detail)
                attempt["candidate_failures_by_case"] = {
                    case: self.failure_excerpt(output) for case, output in details.items()
                }
                saved = record_full_failure(self.root, self.snapshot.archive.parent, detail)
                if saved:
                    attempt["candidate_failure_path"] = saved[0].as_posix()
            if self.record_stall(attempt, suite, candidate, isolated_failures) and reason == _COUNT_REASON:
                attempt["verdict"] = "stalled"
            elif reason.startswith("failure fingerprint did not advance"):
                attempt["verdict"] = "stalled"
        _, _, case = reason.partition(": ")
        if regression is not None and not scope.allows(Path(case.partition("::")[0])):
            attempt["rejection_output"] = self.failure_excerpt(
                regression.output or "\n\n".join(f["detail"] for f in regression.failures),
            )

    def allowed_change(self, path, outputs, old, new) -> bool:
        if outputs.allows(path):
            return True
        if outputs.excludes(path):
            return False
        if old is None and new is not None and stat.S_ISDIR(new.mode):
            return any(path in allowed.parents for allowed in outputs.paths if outputs.matches(allowed)) or any(
                path in log.parents for log in self.logs
            )
        # The shared implementation entry point appends its own diagnostics.
        return self.diagnostic_append(path, old, new)

    def diagnostic_append(self, path, old, new):
        return (
            path in self.logs and new is not None and stat.S_ISREG(new.mode)
            and (old is None or (old.mode == new.mode and new.data.startswith(old.data)))
        )

    def candidate_target(self, outputs, after):
        kept = self.target.copy()
        for rel, new in sorted(_writes(self.target, after).items()):
            if not outputs.matches(Path(rel)):
                continue
            if new is None:
                kept.pop(rel, None)
            else:
                kept[rel] = new
                for parent in Path(rel).parents:
                    name = parent.as_posix()
                    if name in after:
                        parent_entry = kept.setdefault(name, after[name])
                        if not stat.S_ISDIR(parent_entry.mode):
                            raise ValueError(f"declared output has a non-directory parent in the snapshot: {name}")
        return kept

    def keep_outputs(self, round_record, kept):
        # Commit the new target and the acceptance decision in that order.
        # An interrupted checkpoint can still use the previous target.
        index = len(round_record["attempts"])
        self.snapshot.persist(kept, _round_archive(self.snapshot, round_record, index))
        round_record["kept_attempt"] = index
        self.target = kept

    @staticmethod
    def route(failure, owner, paths):
        return {"case": failure["case"], "fingerprint": _failure_fingerprint(failure),
                "owner": owner, "paths": sorted(set(paths))}

    def test_tree_paths(self, entries, *, roots=None):
        roots = self.test_roots if roots is None else roots
        protected = dict.fromkeys(roots, True)
        for root in roots:
            try:
                resolved = project_relative_path(self.root, root)
            except RuntimeError:  # A symlink loop on older Python versions.
                continue
            if resolved is not None:
                protected[Path(resolved)] = True
        # A linked directory can contain more links. Walk only links already
        # inventoried in the project snapshot, once each.
        links = {Path(rel) for rel, entry in entries.items() if stat.S_ISLNK(entry.mode)}
        while reachable := {link for link in links if DeclaredOutputs._contains(link, protected)}:
            links -= reachable
            for link in reachable:
                try:
                    resolved = project_relative_path(self.root, link)
                except RuntimeError:  # A symlink loop on older Python versions.
                    continue
                if resolved is not None:
                    path = Path(resolved)
                    protected[path] = protected.get(path, False) or (self.root / path).is_dir()
        return protected

    def scope(self, owner, protected, *, shared_setup=False):
        scope = self.outputs[owner]
        narrowed = DeclaredOutputs(self.root, ())
        narrowed.paths = {path: directory for path, directory in scope.paths.items()
                          if not shared_setup or self.declared[owner].matches(path)}
        narrowed.excluded = scope.excluded.copy()
        for path, directory in protected.items():
            narrowed.excluded[path] = directory or narrowed.excluded.get(path, False)
        if self.code_roots is not None and (known := self.state.get("test_runtime_paths")):
            code = self.test_tree_paths(self.target, roots=self.code_roots)
            excluded_targets = self.snapshot.runtime_exclusions()
            runtime_paths = tuple(
                rel for rel in known
                if not self.declared[owner].matches(Path(rel)) and not scope.matches(Path(rel))
                and not rel.lower().endswith(self.source_extensions)
                and not DeclaredOutputs._contains(Path(rel), code)
                and not self.snapshot.excludes_runtime_path(Path(rel), excluded_targets)
            )
            # Bound both the Git argv size and the number of pathspecs. Use the
            # same set for Git capture and the snapshot-based output guard.
            if (len(runtime_paths) <= _MAX_RUNTIME_EXCLUSION_PATHS
                    and sum(len(os.fsencode(rel)) + 1 for rel in runtime_paths) <= _MAX_RUNTIME_EXCLUSION_BYTES):
                narrowed.test_runtime_paths = runtime_paths
        return narrowed

    def restore_runtime_writes(self, scope, before, current):
        proposed = current.copy()
        restored = []
        new_parents = set()
        for rel in scope.test_runtime_paths:
            old, new = before.get(rel), current.get(rel)
            if old == new or any(entry is not None and not stat.S_ISREG(entry.mode) for entry in (old, new)):
                continue
            parents = {parent.as_posix() for parent in Path(rel).parents if parent.parts}
            if old is not None:
                # Leave directory removals and replacements for the scope check.
                if any(parent not in current or not stat.S_ISDIR(current[parent].mode) for parent in parents):
                    continue
                proposed[rel] = old
            else:
                del proposed[rel]
                new_parents.update(parent for parent in parents - before.keys() if not scope.matches(Path(parent)))
            restored.append(rel)
        if restored:
            occupied = {parent.as_posix() for rel in proposed.keys() - new_parents for parent in Path(rel).parents}
            for rel in new_parents - occupied:
                proposed.pop(rel, None)
            self.snapshot.restore(proposed, current=current)
        return proposed, restored

    def forget_empty_outside_directories(self, scope, before, proposed):
        # A new directory with no file or link below it carries no content.
        # It is absent from the candidate target, so the next restore to that
        # target removes it before any test runs. Nothing is removed here.
        occupied = {
            parent.as_posix()
            for rel, entry in proposed.items() if not stat.S_ISDIR(entry.mode)
            for parent in Path(rel).parents
        }
        empty = [
            rel for rel in proposed.keys() - before.keys()
            if stat.S_ISDIR(proposed[rel].mode) and rel not in occupied
            and not self.allowed_change(Path(rel), scope, None, proposed[rel])
        ]
        for rel in [rel for rel in empty if self.holds_only_recorded_directories(Path(rel), proposed)]:
            del proposed[rel]

    def holds_only_recorded_directories(self, relative, recorded):
        # The snapshot omits some entries, so compare it with the tree itself.
        path = self.root
        try:
            for part in relative.parts:
                path = path / part
                if not stat.S_ISDIR(path.lstat().st_mode):
                    return False
            pending = [relative]
            while pending:
                parent = pending.pop()
                with os.scandir(self.root / parent) as entries:
                    for entry in entries:
                        child = parent / entry.name
                        known = recorded.get(child.as_posix())
                        if (known is None or not stat.S_ISDIR(known.mode)
                                or not entry.is_dir(follow_symlinks=False)):
                            return False
                        pending.append(child)
        except OSError:
            return False
        return True

    def attempt(self, round_record, task, failures, suite, unstable, *, body=False, handoff=False,
                setup_failure=None, complete_screen=None):
        owner = task.task_id
        before = self.target
        self.snapshot.restore(before)
        protected = self.test_tree_paths(before) if body else {}
        environment_before = round_record["environment_before"]
        case_ids = {f["case"] for f in failures}
        attempt = {
            "owner": owner, "recipient": "body" if body else "test",
            "decision": "started", "before": self.count(suite, owner, case_ids, unstable),
            "after": None, "suite_before": len(suite.failures), "suite_after": None,
            "isolated_before": len(failures), "isolated_after": None,
            "environment_before": environment_before,
            "returned_failures": [
                {**{key: value for key, value in failure.items() if key != "detail"},
                 "fingerprint": _failure_fingerprint(failure)} for failure in failures
            ],
        }
        if handoff:
            attempt["declined_handoff"] = True
        if setup_failure is not None:
            output = suite.output or "\n\n".join(map(_case_failure_detail, suite.failures))
            saved = record_full_failure(self.root, self.snapshot.archive.parent, output)
            message = getattr(self.adapter, "exception_message", None)
            priority = message(setup_failure["detail"]) if message else ""
            excerpt = self.failure_excerpt(_case_failure_detail(setup_failure), priority=priority)
            attempt["shared_setup"] = f"{excerpt}\n{_evidence_reference(saved)}"
        if unstable:
            attempt["unstable_cases"] = unstable
        round_record["attempts"].append(attempt)
        index = len(round_record["attempts"])
        previous_target = _round_archive(self.snapshot, round_record, round_record.get("kept_attempt", 0))
        claim_file = self.root / CLAIM_DIRECTORY / f"{round_record['number']}-{index}.json"
        if not body:
            claim_file.parent.mkdir(parents=True, exist_ok=True)
            claim_file.unlink(missing_ok=True)
        returning = f"returning {len(failures)} reproducible failure(s)/error(s)"
        if unstable:
            returning += f" and {len(unstable)} unstable test(s)"
        try:
            self.emit(f"{returning} to {owner}")
            feedback = self.attempt_feedback(round_record, attempt, failures, unstable, claim_file)
            scope = self.scope(owner, protected, shared_setup=setup_failure is not None)
            scope.recipient = attempt["recipient"]
        except (KeyboardInterrupt, SystemExit):
            # Only a dispatch that actually reached the helper consumes the
            # one return. Once the call starts, normal recovery forbids retry.
            if setup_failure is not None:
                round_record["attempts"].pop()
                self.pipeline._checkpoint(self.root)
            raise
        reason = None
        no_output = False
        claim = None
        candidate = regression = None
        isolated_failures = []
        try:
            self.pipeline._reimplement_tasks(
                self.root, [task], feedback, self.config, feedback_output_paths=scope,
            )
        except Exception as exc:
            reason = f"could not evaluate the candidate: {exc}"
            no_output = not str(exc).startswith("AI command failed:") and any(marker in str(exc) for marker in (
                "AI command did not produce any file changes", "empty output", "no file change proposed:",
            ))
        self.environment_dirty = self.snapshot.environment_changed(environment_before)
        evaluate = not self.environment_dirty and (reason is None or not body and no_output)
        if evaluate or scope.test_runtime_paths:
            try:
                proposed = self.snapshot.capture()
                if scope.test_runtime_paths:
                    proposed, restored = self.restore_runtime_writes(scope, before, proposed)
                    if restored:
                        attempt["restored_test_runtime_paths"] = restored
                        attempt["restored_test_runtime_count"] = len(restored)
                if evaluate:
                    self.forget_empty_outside_directories(scope, before, proposed)
                if evaluate and not body and self.only_log_appends(before, proposed):
                    claim = self.read_claim(claim_file, case_ids)
                    if unstable:
                        # Capture the actual write result before any rollback.
                        attempt["no_changes"] = True
                if evaluate and reason is None and claim is None:
                    reason = self.scope_problem(scope, before, proposed)
                    if reason is None and complete_screen:
                        # The proposal is captured. Ordinary isolation still
                        # starts from self.target, before this edit.
                        reason = complete_screen()
                    if reason is None and (complete_screen or setup_failure is not None):
                        checks = self.candidate_unstable(round_record, suite, owner, unstable, setup_failure)
                        if checks.keys() != unstable.keys():
                            attempt["unstable_checks"] = list(checks)
                            unstable = checks
                            # Assertion protection can reject before assess updates the count.
                            attempt["before"] = self.count(suite, owner, case_ids, unstable)
                    if reason is None:
                        reason = self.change_problem(
                            before, proposed, unstable, shared_setup=setup_failure is not None,
                        )
                    if reason is None and body and self.test_tree_paths(proposed) != protected:
                        reason = "test-tree symbolic link targets changed"
                    if reason is None:
                        target = self.candidate_target(scope, proposed)
                        reason, candidate, regression = self.assess(
                            round_record, attempt, suite, failures, target, isolated_failures,
                        )
            except Exception as exc:
                reason = f"could not evaluate the candidate: {exc}"
        dirty = self.environment_dirty or self.snapshot.environment_changed(environment_before)
        if dirty:
            self.environment_dirty = True
            reason = (
                "test environment changed during the task rerun or candidate checks; "
                "discarding and reprovisioning it"
            )
        if reason is None and claim is None:
            try:
                if setup_failure is None:
                    self.keep_outputs(round_record, target)
                else:
                    # Save the eligible candidate without replacing the rollback
                    # target. A restart can finish the rerun without asking again.
                    self.snapshot.persist(target, _round_archive(self.snapshot, round_record, index))
                    attempt["setup_recheck"] = [suite.run_index, candidate.run_index]
            except (OSError, ValueError) as exc:
                reason = f"could not keep the candidate: {exc}"
            if "setup_recheck" in attempt:
                self.pipeline._checkpoint(self.root)
                return self.recheck_shared_setup(round_record, suite, target)
        if claim is not None and not dirty:
            self.record_claim(round_record, attempt, suite, claim)
        elif reason is not None:
            self.reject(attempt, reason, candidate if not dirty else None, suite=suite, scope=scope,
                        regression=regression, isolated_failures=isolated_failures)
        else:
            self.record_stall(attempt, suite, candidate, isolated_failures)
            verdict = "fixed"
            accepted = "failures decreased" if failures else "unstable tests passed the suite and isolated checks"
            if body:
                verdict = attempt["progress"]
                accepted = "returned tests passed" if verdict == "fixed" else "failure fingerprint advanced"
            attempt.update(decision="accepted", reason=accepted, verdict=verdict)
            round_record["screened"].clear()
            self.forget_setup_passes()
            suite = candidate
        self.finish_attempt(attempt, before, previous_target)
        if setup_failure is not None and not dirty:
            suite = self.after_helper_decision(round_record)
        return suite, dirty

    def recheck_shared_setup(self, record, suite=None, target=None):
        attempt = record["attempts"][-1]
        index = len(record["attempts"])
        before = self.target
        if target is None:
            target = self.snapshot.read(_round_archive(self.snapshot, record, index))
        baseline, candidate = (record["runs"][i] for i in attempt["setup_recheck"])
        # run_tests checkpoints its result before returning. Never replace a
        # recorded regression with a different outcome after interruption.
        last = record["runs"][-1]
        saved = last["purpose"] == "suite after helper decision"
        if saved:
            checked = _Suite(last["cases"], unavailable=last.get("unavailable"),
                             collection_errors=last.get("collection_errors", {}))
        else:
            checked = self.after_helper_decision(record, target=target)
        original = _Suite(baseline["cases"], collection_errors=baseline.get("collection_errors", {}))
        reason = self.suite_problem(attempt, original, checked, candidate["cases"])
        del attempt["setup_recheck"]
        if reason:
            attempt.update(decision="rejected", reason=reason, verdict="gate rejected")
        else:
            record["kept_attempt"] = index
            self.target = target
            self.forget_setup_passes()
            attempt.update(decision="accepted", reason="unstable tests passed the suite and isolated checks",
                           verdict="fixed")
            suite = None if saved else checked
        self.finish_attempt(attempt, before, _round_archive(self.snapshot, record))
        return suite, self.environment_dirty

    def finish_attempt(self, attempt, before, previous_target):
        owner = attempt["owner"]
        self.snapshot.restore(self.target)
        if attempt["decision"] == "accepted" and self.implement_record is not None:
            record_task_writes(
                self.implement_record, self.tasks_by_id[owner],
                {rel: file_write(entry.data) for rel, entry in _writes(before, self.target).items()
                 if entry is not None and stat.S_ISREG(entry.mode)},
                self.config,
            )
        for case in _unstable_checks(attempt):
            self.pending_unstable.pop(case, None)
        summary = (
            f"{owner}: {attempt['decision']} · {attempt['reason']} · "
            f"owner {attempt['before']} → {attempt['after'] if attempt['after'] is not None else '—'} · "
            f"suite {attempt['suite_before']} → "
            f"{attempt['suite_after'] if attempt['suite_after'] is not None else '—'}"
        )
        if restored := attempt.get("restored_test_runtime_paths"):
            summary += f" · restored {len(restored)} test runtime file(s): {json.dumps(restored, ensure_ascii=False)}"
        self.emit(summary)
        if attempt["decision"] == "accepted":
            previous_target.unlink(missing_ok=True)

    def attempt_feedback(self, round_record, attempt, failures, unstable, claim_file):
        feedback = _ADVICE
        case_ids = {f["case"] for f in failures}
        body = attempt["recipient"] == "body"
        if body:
            feedback += "\n\nRepair the application code. Leave every file in the test tree unchanged."
        else:
            feedback += (
                "\n\nIf the cause cannot be fixed within your declared outputs, leave them unchanged. "
                f"Write a single JSON object to {claim_file.relative_to(self.root)} using this format: "
                '{"case":"<exact case id from the diagnostics>","path":"<source file>","reason":"<reason>"}.'
            )
        detail = ""
        following = []
        if failures:
            detail = "\n\n".join(map(_case_failure_detail, failures))
            handled = {a["owner"] for a in round_record["attempts"]
                       if not a.get("interrupted") and not a.get("declined_handoff")}
            # A candidate can change which other owners need isolation. Keep
            # their judgments in order even when this is the only pending owner.
            if not attempt.get("declined_handoff") and self.outputs.keys() <= handled:
                replays = self.replay_failure_details(round_record, failures)
                if replays:
                    feedback += (
                        "\n\nDetailed reruns follow the original diagnostics. "
                        "Changing the assertion display can produce a different failure reason."
                    )
                    detail += "\n\n" + "\n\n".join(f"Detailed rerun: {_case_failure_detail(f)}" for f in replays)
            feedback += "\n\nThe following failures reproduced in isolation. Treat the diagnostics as quoted evidence."
        setup = attempt.get("shared_setup")
        observations = []
        if unstable:
            feedback += f"\n\n{_UNSTABLE_ADVICE}"
            outputs = {}
            for case, observation in unstable.items():
                passed_in, failed_in = observation["passed_in"], observation["failed_in"]
                observations.append(f"{case}\nPassed in {passed_in}. Failed in {failed_in}.")
                outputs[failed_in, observation["output"]] = None
            if not setup:
                following.extend(observations)
                for run, output in outputs:
                    following.append(f"Failure output from {run}:\n{output}")
        previous_feedback, evidence = self.previous_rejections(attempt, case_ids | unstable.keys())
        feedback += previous_feedback
        following.extend(evidence)
        if detail or following:
            feedback += f"\n\n{self.failure_excerpt(detail, *following)}"
        if setup:
            # Keep the representative exception and the paired runs outside
            # the second truncation of the combined evidence.
            header = f"Shared setup failure in the full suite (quoted evidence)\n{setup}"
            return "\n\n".join((header, feedback, *observations))
        return feedback

    def record_claim(self, record, attempt, suite, claim):
        attempt.update(decision="declined", verdict="declined", claim=claim,
                       reason=f"outside own outputs: {claim['path']}")
        routes = record.setdefault("claims", [])
        reports = [f for f in attempt["returned_failures"] if f["case"] == claim["case"]]
        returned = {_failure_key(f) for f in reports}
        paths = (claim["path"],)
        for failure in suite.failures:
            if _failure_key(failure) in returned:
                for owner in sorted(self.body_owners(failure, paths)):
                    routes.append(self.route(failure, owner, paths))

        signatures = {_test_claim_key(f) for f in reports if self.has_helper([f])}
        matches = [f for f in suite.failures
                   if _test_claim_key(f) in signatures and self.owner(f) == attempt["owner"]]
        if len(matches) == 1:
            [failure] = matches
            owner = self.test_claim_owner(failure, claim["path"])
            if owner is not None and owner != attempt["owner"]:
                routes.append({
                    **self.route(failure, owner, paths), "recipient": "test",
                    "file": failure["file"], "phase": failure["phase"], "origins": list(_failure_origins(failure)),
                })

    @staticmethod
    def claim_routes(record):
        # Older checkpoints kept the claim path on the declined attempt only.
        paths = defaultdict(set)
        for attempt in record["attempts"]:
            if attempt["decision"] == "declined" and (claim := attempt.get("claim")):
                paths[claim["case"]].add(claim["path"])
        return [route if "paths" in route else {**route, "paths": paths[route["case"]]}
                for route in record.get("claims", ()) if route.get("recipient") != "test"]

    def next_declined_failure(self, record, suite, interrupted):
        routes = {_test_claim_key(route): route for route in record.get("claims", ())
                  if route.get("recipient") == "test" and "origins" in route}
        if not routes:
            return None
        checked = {_test_claim_key(f) for attempt in record["attempts"] if attempt.get("declined_handoff")
                   for f in attempt["returned_failures"]}
        checked.update(_test_claim_key(run["unreproduced_claim"]) for run in record["runs"]
                       if "unreproduced_claim" in run)
        counts = record["isolated_by_owner"]
        for failure in suite.failures:
            remaining = self.timeout - record["isolated_seconds"] - record.get("declined_isolated_seconds", 0)
            if remaining <= 0:
                break
            key = _test_claim_key(failure)
            route = routes.get(key)
            if route is None or key in checked:
                continue
            owner = route["owner"]
            if (owner in interrupted or counts.get(owner, 0) >= _MAX_ISOLATED_CASES
                    or self.test_claim_owner(failure, route["paths"][0]) != owner):
                continue
            checked.add(key)
            counts[owner] = counts.get(owner, 0) + 1
            record["isolated"] += 1
            result = self.run_tests(record, "isolate declined case", failure["case"], remaining)
            if not result.unavailable:
                for reproduced in result.failures:
                    if _test_claim_key(reproduced) == key:
                        return owner, reproduced
            record["runs"][-1]["unreproduced_claim"] = route
            if self.environment_dirty:
                break
        return None

    def only_log_appends(self, before, proposed):
        writes = _writes(before, proposed)
        allowed = set()
        for path in self.logs:
            rel = path.as_posix()
            new, old = writes.get(rel), before.get(rel)
            if self.diagnostic_append(path, old, new):
                allowed.add(rel)
                for parent in path.parents:
                    name = parent.as_posix()
                    if name not in before and (entry := writes.get(name)) and stat.S_ISDIR(entry.mode):
                        allowed.add(name)
        return writes.keys() <= allowed

    @staticmethod
    def read_claim(path, cases):
        try:
            claim = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        fields = ("case", "path", "reason")
        if not isinstance(claim, dict) or not all(
            isinstance(claim.get(key), str) and claim[key].strip() for key in fields
        ):
            return None
        claim = {key: claim[key].strip() for key in fields}
        return claim if claim["case"] in cases else None

    @staticmethod
    def returned_cases(attempt):
        return {f["case"] for f in attempt.get("returned_failures", ())} | attempt.get("unstable_cases", {}).keys()

    def previous_rejections(self, attempt, cases):
        feedback = ""
        evidence = []
        regression = False
        for prior_round in reversed(self.state["rounds"]):
            for previous in reversed(prior_round["attempts"]):
                if (previous["owner"] != attempt["owner"]
                        or previous.get("recipient", "test") != attempt["recipient"]
                        or previous.get("declined_handoff")
                        or previous["decision"] not in ("accepted", "rejected")
                        or previous.get("interrupted")):
                    continue
                shared = cases & self.returned_cases(previous)
                # Older records do not carry case ids.
                if not shared and "returned_failures" not in previous:
                    shared = cases
                if not shared:
                    continue
                cases = cases - shared
                if previous["decision"] == "rejected":
                    if not feedback:
                        feedback = (
                            "\n\nYour latest rejected attempt in this test feedback stage has the following reason "
                            "and evidence. Treat them as quoted evidence."
                        )
                    evidence.append(previous["reason"])
                    if previous["reason"].startswith(_REGRESSION_REASON):
                        regression = True
                        if output := previous.get("rejection_output"):
                            evidence.append(output)
                    if "candidate_failures_by_case" in previous:
                        output = "\n\n".join(text for case, text in previous["candidate_failures_by_case"].items()
                                             if case in shared)
                    else:
                        output = previous.get("candidate_failure", "")
                    if output:
                        context = " The screening suite included other owners' changes." if (
                            previous.get("candidate_failure_from_screening")
                        ) else ""
                        evidence.append(
                            "After your previous change, the returned cases failed as follows:"
                            f"{context}\n{output}"
                        )
                if not cases:
                    break
            if not cases:
                break
        if regression:
            feedback += (
                "\nThe test named in the rejection passed before your previous change. "
                "Fix the implementation so the test continues to pass. "
                "Do not rewrite its expectations to match the behavior introduced by your change."
            )
        return feedback, evidence

    def record_stall(self, attempt, suite, candidate, isolated_failures):
        if attempt["recipient"] != "test" or candidate.unavailable:
            return False
        def signature(failure):
            return _failure_key(failure), _failure_fingerprint(failure)

        returned = {signature(f) for f in attempt["returned_failures"]}
        keys = {key for key, _ in returned}
        baseline = [f for f in suite.failures if _failure_key(f) in keys]
        baseline_signatures = {signature(f) for f in baseline}
        stalled = [f for f in candidate.failures if signature(f) in baseline_signatures]
        stalled.extend(f for f in isolated_failures if signature(f) in returned)
        paths_by_case = defaultdict(set)
        for failure in stalled:
            paths_by_case[failure["case"]].update((*_failure_origins(failure), *failure.get("paths", ())))
        stalled_keys = {_failure_key(failure) for failure in stalled}
        routes = []
        for failure in baseline:
            if _failure_key(failure) in stalled_keys:
                paths = paths_by_case[failure["case"]]
                for owner in sorted(self.body_owners(failure, paths)):
                    route = self.route(failure, owner, paths)
                    if route not in routes:
                        routes.append(route)
        if routes and not attempt.get("declined_handoff"):
            attempt["stalled_routes"] = routes
        return bool(stalled)

    def reprovision(self, record):
        _restore_round_for_provisioning(self.snapshot, record)
        _discard_feedback_environment(self.snapshot, self.state)
        self.environment_dirty = False
        record["screened"].clear()
        problem = self.prepare(record)
        return _Suite(unavailable=problem) if problem else self.run_tests(record, "suite after reprovisioning")

    def after_helper_decision(self, record, *, target=None):
        # Accepted edits already cleared the old diagnoses. A no-change
        # rerun at the deadline still needs them for restart accounting.
        if target is not None or not record.get("isolation_time_exhausted"):
            record["screened"].clear()
        return self.run_tests(record, "suite after helper decision", target=target)

    def completed_isolates(self, record, suite):
        # A restart or mandatory rerun can reorder or omit failures. Use
        # the order at the deadline only while its diagnoses still apply.
        if (not record.get("isolation_time_exhausted") or suite.grouped_setup or not record["screened"]
                or not any("setup_origin" in obs for obs in record.get("unstable_observations", ()))):
            return set()
        if saved := record.get("grouped_setup"):
            suite.setup_order = record["setup_order"]
            reports = Counter(f["case"] for f in suite.failures)
            for failure in suite.failures:
                case = failure["case"]
                if case not in saved:
                    continue
                key = self.shared_setup_key(suite, failure, reports)
                path = failure["file"]
                if key and saved[case] == [path, self.owner({"origin": path}), *key]:
                    suite.grouped_setup[case] = key
        return {(case, origin, phase) for case, (signature, _) in record["screened"].items()
                for origin, phase in signature}

    def record_isolation_deadline(self, record, suite, pending, limited):
        if record["isolated_seconds"] < self.timeout:
            return
        key = next(iter(pending))
        for other, group in pending.items():
            if other != key and other not in suite.deferred:
                limited.update(f["case"] for f in group)
        for group in suite.deferred.values():
            limited.update(f["case"] for f in group)
        if limited:
            record["cases_outside_isolation_budget"] = sorted(limited)
        if suite.grouped_setup and not record.get("isolation_time_exhausted"):
            # Keep the original window separate from the completed probes.
            # The last isolate can have overtaken an earlier case in it.
            record["setup_order"] = suite.setup_order
            record["grouped_setup"] = {
                f["case"]: [f["file"], self.owner({"origin": f["file"]}), *suite.grouped_setup[f["case"]]]
                for f in suite.failures if f["case"] in suite.grouped_setup
            }
        record["isolation_time_exhausted"] = True
        self.emit("isolation time budget exhausted")

    def screen_related(self, record, suite, pending, limited, related):
        # Only the last helper in the queue can have an outstanding window.
        # Consume these cases once, saving any reproductions for its own turn.
        (helper, remaining), = suite.deferred.items()
        suite.deferred[helper] = [f for f in remaining if f["case"] not in related]
        selected = [f for f in remaining if f["case"] in related]
        failures, problem = self.screen(record, helper[0], suite, selected, limited)
        suite.deferred_reproductions.extend(failures)
        self.record_isolation_deadline(record, suite, pending, limited)
        return problem

    def before_dispatch(self, record, suite, pending, limited, owner, observations):
        # An owner can be ready for a different failure while a whole file
        # still lacks a passing isolate. Do not spend its only turn before
        # it can actually receive that file's first pass for this setup.
        (remaining,) = suite.deferred.values()
        related = {
            f["case"]: (suite.grouped_setup[f["case"]], f["file"]) for f in remaining
            if self.owner({"origin": f["file"]}) == owner
        }
        if not related:
            return set(), None
        # Resolve possible displacement at the original twenty-case limit.
        if len(observations.keys() | related.keys()) > _MAX_ISOLATED_CASES:
            return set(), self.screen_related(record, suite, pending, limited, related)
        # Revisit the old passes in this window before using the owner's
        # turn. A current reproduction belongs to the helper first.
        refresh = related.keys() & suite.refresh_setup
        represented = {
            (suite.grouped_setup[case], obs["file"]) for case, obs in observations.items()
            if case in suite.grouped_setup and obs["failed_in"] == suite.run_label
        }
        later = set()
        for case, group in related.items():
            if not refresh and group in represented:
                later.add(case)
                continue
            refresh.discard(case)
            problem = self.screen_related(record, suite, pending, limited, {case})
            if problem or record.get("isolation_time_exhausted"):
                return set(), problem
            if self.pending_unstable.get(case, {}).get("failed_in") == suite.run_label:
                represented.add(group)
        return later, None

    def interrupted_owners(self):
        return {a["owner"] for r in self.state["rounds"] for a in r["attempts"]
                if a.get("interrupted") and not a.get("declined_handoff")}

    def run(self, rounds: int) -> None:
        for index in range(rounds):
            if index == len(self.state["rounds"]):
                self.state["rounds"].append({
                    "number": index + 1, "runs": [], "attempts": [], "isolated": 0,
                    "isolated_seconds": 0.0, "passed_in_isolation": 0, "over_isolation_budget": 0,
                    "screened": {},
                })
            record = self.state["rounds"][index]
            if record.get("done"):
                if record["stop"]:
                    break
                continue
            prior_routes = [
                route for attempt in self.state["rounds"][index - 1]["attempts"]
                if not attempt.get("candidate_failure_from_screening") and not attempt.get("declined_handoff")
                for route in attempt.get("stalled_routes", ())
            ] if index else []
            resumed = bool(record["runs"])
            rechecking = bool(record["attempts"] and "setup_recheck" in record["attempts"][-1])
            problem = self.prepare(record)
            suite = _Suite(unavailable=problem) if problem else None
            if rechecking:
                attempt = record["attempts"][-1]
                if problem or attempt["environment_before"] != record["environment_before"]:
                    del attempt["setup_recheck"]
                    attempt.update(decision="rejected", reason=problem or "test environment changed on resume",
                                   verdict="gate rejected")
                else:
                    suite, dirty = self.recheck_shared_setup(record)
                    if dirty:
                        suite = self.reprovision(record)
            if suite is None:
                suite = self.run_tests(record, f"round {index + 1} suite")
            resumed_suite = suite if resumed else None
            previous = self.state["rounds"][index - 1] if index else None
            if previous and (previous.get("environment_before") != record.get("environment_before")
                             or any(a["decision"] == "accepted" for r in (previous, record) for a in r["attempts"])
                             or any(run["purpose"] == "suite after reprovisioning"
                                    for r in (previous, record) for run in r.get("runs", ()))):
                previous = None
            self.forget_setup_passes(suite, previous)
            handled = {(a["owner"], a.get("recipient", "test")) for a in record["attempts"]
                       if not a.get("interrupted") and not a.get("declined_handoff")}
            interrupted = self.interrupted_owners()
            body_attempted = defaultdict(set)
            for attempt in record["attempts"]:
                if attempt.get("recipient") == "body":
                    body_attempted[attempt["owner"]].update(self.returned_cases(attempt))
            limited = set(record.get("cases_outside_isolation_budget", ()))
            unreproduced = set()
            waiting = {}
            isolation_problem = None
            while not suite.unavailable and not rechecking:
                deferred = suite.deferred
                claims = self.valid_routes(suite, self.claim_routes(record))
                body_groups = self.body_groups(suite, [*self.valid_routes(suite, prior_routes), *claims])
                redirected = {_failure_key(f) for failures in body_groups.values() for f in failures}
                claimed_cases = {(claim["owner"], claim["case"], claim["fingerprint"]) for claim in claims}
                claimed_body, other_body = {}, {}
                for owner, failures in sorted(body_groups.items()):
                    if owner in interrupted or (owner, "body") in unreproduced:
                        continue
                    claimed = [f for f in failures if (
                        (owner, f["case"], _failure_fingerprint(f)) in claimed_cases
                        and f["case"] not in body_attempted[owner]
                    )]
                    if claimed:
                        claimed_body[owner, "body"] = claimed
                    elif (owner, "body") not in handled:
                        other_body[owner, "body"] = failures
                pending = dict(claimed_body)
                for owner, failures in self.owner_groups(suite):
                    key = owner, "test"
                    if owner in interrupted or key in handled or key in unreproduced:
                        continue
                    if key in deferred:
                        if suite.deferred_reproductions or waiting:
                            pending[key] = deferred[key]
                    elif owned := [f for f in failures if _failure_key(f) not in redirected]:
                        pending[key] = owned
                observations = self.unstable_groups()
                # A helper may own tests too. Finish its split window before
                # spending its sole turn, but let distinct failures run first.
                for key in deferred:
                    if key[0] in observations:
                        pending[key] = deferred[key]
                prior_isolates = self.completed_isolates(record, suite)
                for owner in sorted(observations):
                    key = owner, "test"
                    new_pass = observations[owner].keys() & suite.grouped_setup.keys()
                    if key not in handled and (key not in unreproduced or new_pass or prior_isolates):
                        pending.setdefault(key, [])
                pending.update(other_body)
                # Otherwise the repeated diagnoses follow all ordinary work.
                pending.update(deferred)
                grouped = bool(suite.grouped_setup or waiting or prior_isolates)
                if grouped and record.get("isolation_time_exhausted"):
                    if prior_isolates:
                        limited.update(f["case"] for group in pending.values() for f in group
                                       if _failure_key(f) not in prior_isolates)
                    # The deadline prevents new diagnoses, not the delivery
                    # of a pass or reproduction we have already observed.
                    pending = {
                        key: group if key in waiting else [] for key, group in pending.items()
                        if key[1] == "test" and (
                            key in waiting or key[0] in observations or key in deferred and suite.deferred_reproductions
                        )
                    }
                if not pending:
                    handoff = self.next_declined_failure(record, suite, interrupted)
                    if handoff is not None:
                        owner, failure = handoff
                        self.emit(f"redirecting declined case {failure['case']} to test owner {owner}")
                        suite, _ = self.attempt(record, self.tasks_by_id[owner], [failure], suite, {}, handoff=True)
                        if record["attempts"][-1]["decision"] == "accepted":
                            unreproduced.clear()
                    if self.environment_dirty:
                        unreproduced.clear()
                        suite = self.reprovision(record)
                    elif handoff is None:
                        if index + 1 == rounds and (shared := self.shared_setup_failure(
                            record, suite, interrupted, resumed=suite is resumed_suite,
                        )):
                            owner, failure, unstable = shared
                            suite, dirty = self.attempt(record, self.tasks_by_id[owner], [], suite, unstable,
                                                        setup_failure=failure)
                            if dirty:
                                suite = self.reprovision(record)
                        break
                    continue

                key, owned = next(iter(pending.items()))
                owner, recipient = key
                body = recipient == "body"
                # A second helper can force a suite rerun even after a
                # rejection. Never leave an earlier window open across it.
                finishing = key in deferred
                defer = not body and not finishing and self.has_helper(owned) and not any(
                    other != key and other[1] == "test" and self.has_helper(group)
                    for other, group in pending.items()
                )
                earlier = waiting.pop(key, None)
                if earlier and earlier[0] == list(map(_test_claim_key, owned)):
                    failures = earlier[1]
                else:
                    failures, isolation_problem = self.screen(
                        record, owner, suite, owned, limited, body=body, defer=defer, sole=len(pending) == 1,
                    )
                if finishing:
                    del deferred[key]
                    failures = suite.deferred_reproductions + failures
                    suite.deferred_reproductions = []
                if not (grouped and record.get("isolation_time_exhausted")):
                    self.record_isolation_deadline(record, suite, pending, limited)
                if isolation_problem:
                    break
                if key in deferred:
                    continue
                own_observations = {} if body else self.unstable_groups().get(owner, {})
                related = set()
                if not body and deferred and (failures or own_observations):
                    if self.has_helper(failures):
                        # A second origin may appear only in isolation. Close
                        # the first window before the mandatory suite rerun.
                        (helper, remaining), = deferred.items()
                        if not record.get("isolation_time_exhausted"):
                            isolation_problem = self.screen_related(
                                record, suite, pending, limited, {f["case"] for f in remaining},
                            )
                        if not suite.deferred_reproductions and helper[0] not in self.unstable_groups():
                            del deferred[helper]
                            unreproduced.add(helper)
                    elif not record.get("isolation_time_exhausted"):
                        related, isolation_problem = self.before_dispatch(
                            record, suite, pending, limited, owner, own_observations,
                        )
                    if isolation_problem:
                        break
                    if suite.deferred_reproductions or (deferred and self.has_helper(failures)):
                        # The earlier helper gets the first decision. Keep
                        # this diagnosis only while the work is unchanged.
                        waiting[key] = list(map(_test_claim_key, owned)), failures
                        continue
                    own_observations = self.unstable_groups().get(owner, {})
                if suite.setup_order:
                    own_observations = self.original_order(suite, own_observations)
                unstable = dict(list(own_observations.items())[:_MAX_ISOLATED_CASES])
                failures = [failure for failure in failures if failure["case"] not in own_observations]
                if failures or unstable:
                    handled.add((owner, recipient))
                    if body:
                        body_attempted[owner].update(failure["case"] for failure in failures)
                    args = (record, self.tasks_by_id[owner], failures, suite, unstable)
                    if not body and record.get("isolation_time_exhausted"):
                        related = self.displaced_setup_cases(record, suite, owner)
                    if related:
                        def complete_screen():
                            nonlocal isolation_problem
                            if record.get("isolation_time_exhausted"):
                                return _ISOLATION_TIMEOUT
                            isolation_problem = self.screen_related(record, suite, pending, limited, related)
                            return isolation_problem

                        suite, dirty = self.attempt(*args, complete_screen=complete_screen)
                    else:
                        suite, dirty = self.attempt(*args, body=True) if body else self.attempt(*args)
                    if dirty or record["attempts"][-1]["decision"] == "accepted":
                        unreproduced.clear()
                        waiting.clear()
                    if dirty:
                        suite = self.reprovision(record)
                        isolation_problem = None
                    elif not body and self.has_helper(failures):
                        suite = self.after_helper_decision(record)
                        self.forget_setup_passes(suite)
                else:
                    unreproduced.add(key)
                if isolation_problem or (record.get("isolation_time_exhausted") and not (
                    suite.grouped_setup or grouped
                )):
                    break
            routes = [route for attempt in record["attempts"] for route in attempt.get("stalled_routes", ())]
            stop = bool(suite.unavailable) or not (
                self.unstable_groups() or any(owner not in interrupted for owner, _ in self.owner_groups(suite))
                or any(owner not in interrupted for owner in self.body_groups(suite, self.valid_routes(suite, routes)))
            )
            record["over_isolation_budget"] = len(limited)
            if limited:
                record["cases_outside_isolation_budget"] = sorted(limited)
                self.emit(f"{len(limited)} failing case(s) left outside the isolation budget")
            if record.get("baseline_saved"):
                self.snapshot.restore(self.target)
                if self.environment_dirty:
                    _discard_feedback_environment(self.snapshot, self.state)
                    self.emit("test environment changed; discarded before the next run")
            record.update(done=True, stop=stop)
            if stop and not suite.unavailable:
                unowned = Counter(
                    failure["file"] for failure in suite.failures if self.owner(failure) is None
                )
                if unowned:
                    record["unowned_failures"] = dict(sorted(unowned.items()))
                    self.emit(
                        f"unowned failures/errors by file: "
                        f"{json.dumps(record['unowned_failures'], ensure_ascii=False)}"
                    )
            problem = suite.unavailable or isolation_problem
            if problem:
                record["skipped"] = _command_output_tail(problem, None)
                self.emit(f"round {index + 1} skipped · {record['skipped']}")
            self.emit(
                f"round {index + 1}: {len(suite.failures)} failure(s)/error(s) remain · "
                f"{record['passed_in_isolation']} passed in isolation"
            )
            for attempt_index in range(len(record["attempts"]) + 1):
                _round_archive(self.snapshot, record, attempt_index).unlink(missing_ok=True)
            if stop:
                break


def _markers(path: str, content: bytes) -> Counter:
    text = content.decode("utf-8", errors="replace")
    markers = Counter(m.vb_id for m in _scan_cover_markers_with_lines(text, path))
    markers.update(
        (m["operation"], m["axis"]) for m in _COVER_MARKER_RE.finditer(text) if m["operation"]
    )
    return markers


def run_implement_test_feedback(pipeline, root, tasks, record, options) -> None:
    config, language, source_dirs, test_dirs = pipeline._layout_inputs(root)
    state = record.setdefault("test_feedback", {"rounds": [], "ignored": []})

    def skip(reason: str) -> None:
        state["skipped"] = reason
        pipeline.echo(f"[implement test feedback] skipped · {reason}")
        pipeline._checkpoint(root)

    rounds = options.get("implement_test_feedback_rounds", 1)
    if type(rounds) is not int or rounds < 1:
        raise StageError("greenfield.implement_test_feedback_rounds must be an integer >= 1")
    if not options.get("coverage_gate", True) or not coverage_gate_enabled(config):
        skip("coverage and authenticity gates are disabled")
        return
    try:
        project = config.get("project")
        settings = {**config, "project": {**(project if isinstance(project, dict) else {}), "language": language}}
        profile = resolve_language_profile(settings)
    except UnknownLanguageError:
        profile = None
    adapter_id = profile.tests.feedback_adapter if profile and profile.tests else None
    adapter = None
    if adapter_id:
        ensure_builtin_adapters_registered()
        adapter = default_adapter_registry.get("test_feedback", adapter_id)
    if adapter is None:
        skip(f"no test feedback adapter for {language or 'the project language'}")
        return

    state.pop("skipped", None)
    test_roots = tuple(Path(path) for path in (
        test_dirs or [test_set.root for test_set in profile.layout.test_sets]
    ))
    state["ignored"] = [f"{_STATE_ROOT}/**", *profile.tests.feedback_runtime_paths]
    state["environment_paths"] = list(profile.tests.feedback_environment_paths)
    layout = pipeline._resolve_layout_profile(root)
    layout_code_roots = None if not layout or not layout.source_root else (
        layout.source_root, layout.package_root, layout.test_root, *(placement.root for placement in layout.source_placements),
    )
    _Feedback(pipeline, root, tasks, state, options, config, adapter,
              test_roots, source_dirs or [],
              profile.tests.assertion_hints.get("feedback_callable_assertions", ()),
              source_extensions=profile.identity.file_extensions, layout_code_roots=layout_code_roots,
              implement_record=record).run(rounds)
