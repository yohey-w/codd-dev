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
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile, ZipInfo

from codd.ai_usage import resolve_usage_log
from codd.ansi import strip_ansi
from codd.greenfield.pipeline import (
    EnvironmentProvisionError,
    StageError,
    _declared_output_is_file_path,
    _is_glob_decl,
)
from codd.implementer import COMMENT_PREFIX_BY_SUFFIX, _resolve_design_path
from codd.languages.builtin_adapters import ensure_builtin_adapters_registered
from codd.languages.contract import resolve_language_profile
from codd.languages.registry import UnknownLanguageError, default_adapter_registry
from codd.operational_e2e_audit import _COVER_MARKER_RE
from codd.path_safety import iter_project_glob
from codd.reference_resolution import AUDIT_RELATIVE_PATH
from codd.repair.history import record_full_failure
from codd.repair.verify_runner import VerifyRunner, _command_output_tail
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
_UNSTABLE_REASON = "unstable test still fails"
_UNSTABLE_ASSERTIONS_REASON = "unstable test assertions changed"
_STATE_ROOT = Path(".codd")
STATE_DIRECTORY = f"{_STATE_ROOT}/implement-test-feedback"
_ARCHIVE = f"{STATE_DIRECTORY}/rollback.zip"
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
        self.excluded: dict[Path, bool] = {}
        for raw in outputs:
            name = raw.strip().replace("\\", "/")
            path = Path(name)
            absolute = path.is_absolute()
            relative = bool(path.parts) and not absolute and ".." not in path.parts and ":" not in name
            if expand_globs and (absolute or relative) and _is_glob_decl(name):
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
            self.paths[path] = target.is_dir() or (
                not target.exists() and (name.endswith("/") or not _declared_output_is_file_path(name))
            )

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

    def _walk(self, pending, excluded=()):
        while pending:
            path = pending.pop()
            rel = path.relative_to(self.root)
            name = rel.as_posix()
            if rel.name in _VERSION_CONTROL_METADATA or rel in excluded or any(
                fnmatchcase(name, pattern)
                or (pattern.endswith("/**") and fnmatchcase(name, pattern[:-3]))
                for pattern in self.ignored
            ):
                continue
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            yield name, path, mode
            if stat.S_ISDIR(mode):
                pending.extend(sorted(path.iterdir(), reverse=True))

    def capture(self) -> dict[str, _Entry]:
        entries: dict[str, _Entry] = {}
        for rel, path, mode in self._walk(list(self.root.iterdir()), self.environment_paths):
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

    def restore(self, before: dict[str, _Entry]) -> None:
        # Older rollback archives may still include repository metadata.
        before = {name: entry for name, entry in before.items()
                  if not _VERSION_CONTROL_METADATA.intersection(Path(name).parts)}
        current = self.capture()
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


def _pending_archive(snapshot, round_record, index) -> Path:
    return snapshot.archive.with_name(f"pending-{round_record['number']}-{index}.zip")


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
        if had_baseline and snapshot.environment_changed(round_record.get("environment_before")):
            _discard_feedback_environment(snapshot, state)
        round_record["screened"].clear()
        for index, attempt in enumerate(round_record["attempts"], 1):
            if attempt["decision"] != "started":
                continue
            if had_baseline and _pending_archive(snapshot, round_record, index).is_file():
                attempt.update(decision="pending", reason="awaiting the candidate suite")
                continue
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


def _writes(before, after):
    return {rel: after.get(rel) for rel in before.keys() | after.keys()
            if before.get(rel) != after.get(rel)}


def _failure_origins(failure):
    return failure.get("origins") or (failure["origin"],)


def _case_failure_detail(failure: dict) -> str:
    return f"{failure['case']} ({failure['phase']}, {failure['origin']})\n{failure['detail']}"


_FINGERPRINT_VARIABLE = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|"
    r"\b(?:0x[0-9a-f]+|[0-9a-f]{8,})\b|\d+", re.IGNORECASE,
)


def _failure_fingerprint(failure):
    if "fingerprint" in failure:
        return failure["fingerprint"]
    origin = failure["origin"]
    function = ""
    if origin:
        frames = re.findall(rf'{re.escape(origin)}(?::\d+(?::\d+)?:?|"\s*,\s*line\s+\d+)'
                            r'\s+in\s+(\S+)', failure["detail"])
        if frames:
            function = frames[-1]
    lines = failure["detail"].splitlines()
    messages = [line.removeprefix("E ").strip() for line in map(str.strip, lines)
                if line.startswith("E ")]
    if not messages:
        messages = [line.strip() for line in lines if line.strip()]
    head = messages[0] if messages else ""
    typed = re.search(r'(?:^|:\s+)([\w.]+(?:Error|Exception|Failure))(?=\s*:|$)', head)
    if typed:
        head = head[typed.start(1):]
    return f"{origin}|{function}|{_FINGERPRINT_VARIABLE.sub('#', head[:500])}"


def _failure_key(failure):
    return failure["case"], failure["origin"], failure["phase"]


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
    def __init__(self, pipeline, root, tasks, state, options, config, adapter, test_roots, sources,
                 callable_assertions):
        self.pipeline = pipeline
        self.root = root
        self.tasks = tasks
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
        self.callable_assertions = callable_assertions
        self.tasks_by_id = {task.task_id: task for task in tasks}
        self.snapshot = _Snapshot(root, tuple(state["ignored"]), state["environment_paths"])
        self.target: dict[str, _Entry] = {}
        self.environment_dirty = False
        self.outputs: dict[str, DeclaredOutputs] = {}
        self.declared = {task.task_id: DeclaredOutputs(root, task.expected_outputs) for task in tasks}
        self.suite_cache = self.snapshot.archive.with_name("last-suite.zip")
        self.suites = self.load_last_suite()
        self.candidate_unstable = []
        self.isolated_failures = {}
        self.logs = {AUDIT_RELATIVE_PATH}
        try:
            usage_log = resolve_usage_log(config, root)
        except (OSError, ValueError):
            usage_log = None
        if usage_log is not None and usage_log.is_relative_to(root) and not usage_log.is_dir():
            self.logs.add(usage_log.relative_to(root))

    def load_last_suite(self):
        last_round = next((r["number"] for r in reversed(self.state["rounds"]) if r.get("done")), None)
        if last_round is not None:
            try:
                saved = json.loads(self.snapshot.read(self.suite_cache)["suite.json"].data)
                if saved["round"] == last_round:
                    return {bytes.fromhex(saved["tree"]): _Suite(**saved["suite"])}
            except (OSError, ValueError, KeyError, TypeError, BadZipFile):
                pass
        return {}

    def remember_last_suite(self, record, suite):
        self.suites = {key: result for key, result in self.suites.items() if result is suite}
        if not self.suites:
            return
        key = next(iter(self.suites))
        payload = {"round": record["number"], "tree": key.hex(), "suite": vars(suite)}
        try:
            self.snapshot.persist({"suite.json": _Entry(stat.S_IFREG | 0o600, json.dumps(payload).encode())},
                                  self.suite_cache)
        except OSError:
            # State caches are optional. A missing entry forces a fresh suite.
            pass

    def round_outputs(self) -> dict[str, DeclaredOutputs]:
        outputs = {task.task_id: DeclaredOutputs(self.root, task.expected_outputs) for task in self.tasks}
        self.add_provenance_claims(outputs)
        for owner, scope in outputs.items():
            for other, claims in outputs.items():
                if other != owner:
                    scope.exclude_claims(claims)
        return outputs

    def add_provenance_claims(self, outputs: dict[str, DeclaredOutputs]) -> None:
        banners = []
        for rel, entry in sorted(self.target.items()):
            path = Path(rel)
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

    def failure_excerpt(self, output: str, *following: str) -> str:
        # The following sections already contain excerpts and their file
        # references. Keep those references distinct when bounding the join.
        full = "\n\n".join(filter(None, (output, *following)))
        summary = "\n\n".join(filter(None, (_group_evidence_lines(output), *following)))
        excerpt = _command_output_tail(summary, None)
        saved = record_full_failure(self.root, self.snapshot.archive.parent, full)
        if excerpt == full.strip():
            return excerpt
        return f"{excerpt}\n{_evidence_reference(saved)}"

    def prepare(self, round_record) -> str | None:
        try:
            self.pipeline._provision_env(self.root)
            invocation = VerifyRunner(self.root, self.config).feedback_test_command(self.config)
        except (EnvironmentProvisionError, OSError, ValueError) as exc:
            return f"test environment unavailable: {exc}"
        if invocation is None:
            return "no test command detected"
        self.command, self.cwd, self.env, self.timeout = invocation
        self.display = self.command if isinstance(self.command, str) else shlex.join(self.command)
        try:
            self.target = self.snapshot.capture()
            self.outputs = self.round_outputs()
            environment = self.snapshot.environment_fingerprint()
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

    def _execute_tests(self, case, timeout, started, *, detailed=False) -> tuple[_Suite, str]:
        shell = isinstance(self.command, str)
        output_tail = ""
        try:
            with tempfile.TemporaryDirectory(prefix="codd-test-feedback-") as directory:
                scratch = Path(directory)
                options = {"detailed": True} if detailed else {}
                env = self.adapter.environment(self.env, scratch, self.root, self.sources, case, **options)
                with subprocess.Popen(
                    self.adapter.instrument_command(self.command, scratch),
                    cwd=self.cwd, env=env, shell=shell, text=True,
                    errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    start_new_session=os.name == "posix",
                ) as process:
                    try:
                        remaining = max(0.0, started + timeout - time.monotonic())
                        out, err = process.communicate(timeout=remaining)
                    except (subprocess.TimeoutExpired, KeyboardInterrupt, SystemExit):
                        if os.name == "posix":
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        else:
                            process.kill()
                        process.wait()
                        raise
                output = _captured_test_output(out, err)
                output_tail = _command_output_tail(strip_ansi(out), strip_ansi(err))
                cases, failures, unavailable, collection_errors = self.adapter.read(
                    scratch, process.returncode, output_tail,
                )
                result = _Suite(cases, failures, unavailable, collection_errors=collection_errors, output=output)
                if has_unreported_launch := getattr(self.adapter, "has_unreported_launch", None):
                    result.unreported_launch = has_unreported_launch(scratch)
        except subprocess.TimeoutExpired as exc:
            result = _Suite(
                unavailable=f"test command exceeded {timeout:g}s", timed_out=True,
                output=_captured_test_output(exc.stdout, exc.stderr),
            )
        except (OSError, ValueError) as exc:
            result = _Suite(unavailable=f"test command unavailable: {exc}")
        return result, output_tail

    def run_tests(self, round_record, purpose, case=None, timeout=None, *, target=None) -> _Suite:
        # Each command starts with the round baseline and the selected outputs.
        target = self.target if target is None else target
        self.snapshot.restore(target)
        started = time.monotonic()
        self.pipeline.echo(f"[implement test feedback] {purpose}: {self.display}" + (f" [{case}]" if case else ""))
        timeout = self.timeout if timeout is None else timeout
        result, output_tail = self._execute_tests(case, timeout, started)
        if self.snapshot.environment_changed(round_record["environment_before"]):
            self.environment_dirty = True
            result.unavailable = "test environment changed during test execution"
        if case and set(result.cases) != {case} and result.unavailable is None:
            result.unavailable = _MISSING_SELECTED_CASE
        if purpose == "isolate":
            round_record["isolated_seconds"] += time.monotonic() - started
        # Resolve ownership against the artifacts used to start this run.
        self.snapshot.restore(target)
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
        round_record["runs"].append(event)
        result.run_label = f"round {round_record['number']} run {len(round_record['runs'])} ({purpose})"
        summary = f"{purpose}: {len(result.failures)} failure(s)/error(s)"
        if result.unavailable:
            summary += f" · {event['unavailable']}"
        if result.collection_errors:
            summary += f" · collection failed in {', '.join(result.collection_errors)}"
        self.emit(summary)
        return result

    @staticmethod
    def fingerprints(suite):
        by_case = defaultdict(list)
        for failure in suite.failures:
            by_case[failure["case"]].append(_failure_fingerprint(failure))
        return dict(by_case)

    def full_suite(self, round_record, purpose, target):
        digest = hashlib.sha256()
        for name, entry in sorted(target.items()):
            digest.update(json.dumps((name, entry.mode, len(entry.data))).encode())
            digest.update(entry.data)
        environment = round_record["environment_before"]
        digest.update(json.dumps((self.command, str(self.cwd), self.env, environment), sort_keys=True).encode())
        key = digest.digest()
        if key in self.suites and not self.snapshot.environment_changed(environment):
            result = self.suites[key]
            round_record.setdefault("reused_suites", []).append({"purpose": purpose, "from": result.run_label})
            self.snapshot.restore(target)
            return result
        result = self.run_tests(round_record, purpose, target=target)
        if not result.unavailable:
            self.suites[key] = result
        return result

    def replay_failure_details(self, round_record, failures) -> list[dict]:
        needs_replay = getattr(self.adapter, "needs_failure_replay", None)
        if needs_replay is None:
            return failures

        def signature(failure):
            return failure["phase"], tuple(_failure_origins(failure)), tuple(failure.get("location") or ())

        details = {}
        for case in dict.fromkeys(f["case"] for f in failures if needs_replay(f["detail"])):
            timeout = self.timeout - round_record["isolated_seconds"]
            if timeout <= 0:
                break
            started = time.monotonic()
            try:
                replay, _ = self._execute_tests(case, timeout, started, detailed=True)
            finally:
                self.snapshot.restore(self.target)
                round_record["isolated_seconds"] += time.monotonic() - started
            if (replay.unavailable or replay.unreported_launch or replay.collection_errors
                    or replay.cases != {case: "failed"}):
                continue
            original = Counter(signature(f) for f in failures if f["case"] == case)
            observed = Counter(map(signature, replay.failures))
            if original != observed:
                continue
            for failure in replay.failures:
                key = signature(failure)
                if observed[key] == 1 and not needs_replay(failure["detail"]):
                    details[case, key] = failure["detail"]

        # Only the prompt's copy of the failure gets the replacement text.
        return [
            {**f, "detail": details.get((f["case"], signature(f)), f["detail"])}
            if needs_replay(f["detail"]) else f for f in failures
        ]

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

    def body_owner(self, failure, claim=None, *, test_owner=None):
        test_owner = test_owner or self.owner({"origin": failure["file"]})
        if test_owner is None or not self.tasks_by_id[test_owner].dependencies:
            return None
        dependencies = self.tasks_by_id[test_owner].dependencies
        paths = [claim] if claim is not None else list(dict.fromkeys(
            path for path in (*_failure_origins(failure), *failure.get("paths", ()))
            if path and not self.in_test_tree(path)
        ))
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
        return next(iter(owners)) if len(owners) == 1 else None

    def body_groups(self, suite, routes):
        grouped = defaultdict(list)
        for failure in suite.failures:
            origins = _failure_origins(failure)
            owner = None
            if len(origins) == 1 and origins[0] and not self.in_test_tree(origins[0]):
                owner = self.body_owner(failure, origins[0])
            for route in routes:
                if (route["owner"] in self.tasks_by_id and route["case"] == failure["case"]
                        and route["fingerprint"] == _failure_fingerprint(failure)):
                    owner = route["owner"]
                    break
            if owner is not None:
                grouped[owner].append(failure)
        return grouped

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
            self.pending_unstable.setdefault(case, observation)
        self.pipeline._checkpoint(self.root)

    def unstable_groups(self) -> dict[str, dict[str, dict]]:
        grouped = defaultdict(dict)
        for case, observation in self.pending_unstable.items():
            owner = self.owner({"origin": observation["file"]})
            if owner is not None:
                grouped[owner][case] = observation
        return grouped

    def screen(self, round_record, owner, suite, failures, limited, *, body=False) -> tuple[list[dict], str | None]:
        screened = round_record["screened"]
        isolated_by_owner = round_record.setdefault("isolated_by_owner", {})
        by_case = defaultdict(set)
        for failure in failures:
            by_case[failure["case"]].add((failure["origin"], failure["phase"]))
        reproduced_for_owner = []
        # Cap each pass over an owner's failures and keep cumulative round counts.
        for index, (case, signature) in enumerate(by_case.items()):
            remaining = self.timeout - round_record["isolated_seconds"]
            if index >= _MAX_ISOLATED_CASES or remaining <= 0:
                limited.add(case)
                continue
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
            reproduced_for_owner.extend(item for item in reproduced if body or self.owner(item) == owner)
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

    def integrity_problem(self, before, after, unstable_files: set[str]) -> str | None:
        for rel in sorted(before.keys() | after.keys()):
            if not self.in_test_tree(rel) or before.get(rel) == after.get(rel):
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
        return None

    def count(self, suite, failures, unstable, changed, baseline, *, isolated=False) -> int:
        returned = {_failure_key(f) for f in failures}
        cases = {f["case"] for f in failures}
        changed = set(changed)
        count = 0
        for failure in suite.failures:
            case = failure["case"]
            if case in unstable:
                continue
            key = _failure_key(failure)
            if key in returned:
                count += 1
                continue
            touched = failure["file"] in changed or changed.issuperset(_failure_origins(failure))
            if isolated:
                # A returned error can move between phases in isolation.
                # Charge a changed file for a new error, rather than that move.
                count += touched and (case, _failure_fingerprint(failure)) not in baseline
            else:
                count += (case in cases or touched) and key not in baseline
        return count

    def change_problem(self, outputs, before, after, unstable) -> str | None:
        outside = [rel for rel, new in _writes(before, after).items() if not self.allowed_change(
            Path(rel), outputs, before.get(rel), new
        )]
        if outside:
            return f"write outside declared outputs: {', '.join(sorted(outside))}"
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
        return self.integrity_problem(before, after, unstable_files)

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

    @staticmethod
    def suite_problem(suite, candidate):
        if candidate.unavailable:
            return "candidate suite could not complete"
        if candidate.collection_errors.keys() - suite.collection_errors.keys():
            return "candidate introduced collection errors"
        if list(candidate.cases.values()).count("skipped") > list(suite.cases.values()).count("skipped"):
            return "runtime skip/xfail increased"
        return None

    def isolate(self, round_record, case, purpose, target, deadline):
        exceeded = "candidate isolation exceeded the test time budget"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, exceeded
        result = self.run_tests(round_record, purpose, case, remaining, target=target)
        if result.timed_out:
            return None, exceeded
        if result.unavailable or result.cases[case] == "skipped":
            return None, f"candidate could not verify {case}"
        return result, None

    def check_returned(self, record, attempt, suite, candidate, target, changes, deadline):
        failures = attempt["returned_failures"]
        unstable = attempt.get("unstable_cases", {})
        case_ids = list(dict.fromkeys(f["case"] for f in failures))
        baseline = {_failure_key(f) for f in suite.failures}
        attempt["before"] = self.count(suite, failures, unstable, (), baseline)
        attempt["after"] = self.count(candidate, failures, unstable, changes, baseline)
        attempt["suite_after"] = len(candidate.failures)
        attempt["isolated_after"] = None
        isolated_failures = self.isolated_failures[id(attempt)] = []
        for case in unstable:
            if candidate.cases.get(case) != "passed":
                return f"{_UNSTABLE_REASON}: {case}"
        body = attempt["recipient"] == "body"
        if body and any(suite.cases.get(case) != "failed" for case in case_ids):
            return "returned failure no longer reproduces in the baseline suite"
        count_problem = None
        if not body and failures and attempt["after"] >= attempt["before"]:
            count_problem = _COUNT_REASON

        isolated_after = 0
        progress = []
        # Confirm a source owner's progress with the original test files,
        # even when the combined suite contains other owners' test edits.
        isolation_target = self.combine(self.target, [changes]) if body else target
        returned = {_failure_key(f) for f in failures}
        known_errors = {(f["case"], _failure_fingerprint(f)) for f in suite.failures}
        for case in case_ids:
            result, problem = self.isolate(record, case, "candidate isolate", isolation_target, deadline)
            if problem:
                return count_problem or problem
            isolated_failures.extend(result.failures)
            if body:
                for observed, original in ((candidate, suite.failures), (result, failures)):
                    before = {_failure_fingerprint(f) for f in original
                              if f["case"] == case and _failure_key(f) in returned}
                    if observed.cases.get(case) == "passed":
                        progress.append("fixed")
                    elif (before and observed.cases.get(case) == "failed" and
                          (after := set(self.fingerprints(observed).get(case, ()))) and before.isdisjoint(after)):
                        progress.append("progressed")
                    else:
                        return f"failure fingerprint did not advance: {case}"
            else:
                isolated_after += self.count(result, failures, unstable, changes, known_errors,
                                             isolated=True)
                if candidate.cases.get(case) == "failed" and result.cases[case] == "passed":
                    self.candidate_unstable.append((case, result, candidate))
        for case in unstable:
            for _ in range(_UNSTABLE_VERIFICATION_RUNS):
                result, problem = self.isolate(record, case, "candidate unstable isolate", target, deadline)
                if problem:
                    return problem
                isolated_failures.extend(result.failures)
                if result.cases[case] != "passed":
                    return f"{_UNSTABLE_REASON}: {case}"

        attempt["isolated_after"] = isolated_after
        if body:
            attempt["progress"] = "progressed" if "progressed" in progress else "fixed"
        return count_problem

    def defer_unstable(self, record, case, passed, failed):
        self.observe_unstable(record, case, passed, failed)
        deferred = record.setdefault("deferred_unstable", [])
        if case not in deferred:
            deferred.append(case)

    def regression(self, record, attempts, suite, candidate, before, target, deadline, *, baseline_errors=None):
        for case, status in suite.cases.items():
            if status != "passed" or candidate.cases.get(case) == "passed":
                continue
            for _ in range(_CANDIDATE_REGRESSION_RUNS):
                result, problem = self.isolate(record, case, "candidate isolate", target, deadline)
                if problem:
                    return problem, None, None
                if result.cases[case] == "passed":
                    if candidate.cases.get(case) == "failed":
                        self.candidate_unstable.append((case, result, candidate))
                    break
            if result.cases[case] == "passed":
                continue
            for passed in range(_BASELINE_REGRESSION_RUNS):
                baseline, problem = self.isolate(record, case, "baseline isolate", before, deadline)
                if problem:
                    return problem, None, None
                if baseline.cases[case] != "passed":
                    for attempt in attempts:
                        attempt.setdefault("baseline_failures", []).append({
                            "case": case, "passed": passed, "failed": 1,
                        })
                    if baseline_errors is not None:
                        baseline_errors.update(
                            (_failure_key(failure), _failure_fingerprint(failure)) for failure in baseline.failures
                        )
                    self.observe_unstable(record, case, suite, baseline)
                    break
            else:
                return f"{_REGRESSION_REASON}: {case}", case, result
        return None, None, None

    @staticmethod
    def combine(before, changes):
        combined = before.copy()
        for delta in changes:
            for path, entry in delta.items():
                if entry is None:
                    combined.pop(path, None)
                else:
                    combined[path] = entry
        return combined

    def culprit(self, before, active, changes, passes):
        # A repair can interact with another repair. Try omissions first,
        # then replay in generation order when the result is ambiguous.
        def check(identifiers):
            return passes(self.combine(before, (changes[index] for index in identifiers)))

        if len(active) == 1:
            return active[0]
        omissions = []
        for index in active:
            result = check(other for other in active if other != index)
            if result is None:
                return None
            if result:
                omissions.append(index)
        if len(omissions) == 1:
            return omissions[0]
        for end, index in enumerate(active, 1):
            result = check(active[:end])
            if result is None:
                return None
            if not result:
                return index
        return None

    def reject(self, attempt, reason, candidate=None, *, culprit=False, regression=None):
        attempt.update(decision="rejected", reason=reason, verdict="culprit" if culprit else "gate rejected")
        if candidate is not None:
            cases = {f["case"] for f in attempt["returned_failures"]} | attempt.get("unstable_cases", {}).keys()
            failures = [*candidate.failures, *self.isolated_failures.get(id(attempt), ())]
            detail = "\n\n".join(dict.fromkeys(_case_failure_detail(f) for f in failures if f["case"] in cases))
            if detail:
                attempt["candidate_failure"] = self.failure_excerpt(detail)
                saved = record_full_failure(self.root, self.snapshot.archive.parent, detail)
                if saved:
                    attempt["candidate_failure_path"] = saved[0].as_posix()
            if self.record_stall(attempt, candidate) and "did not decrease" in reason:
                attempt["verdict"] = "stalled"
            elif "fingerprint did not advance" in reason:
                attempt["verdict"] = "stalled"
        _, _, case = reason.partition(": ")
        scope = self.scope(attempt["owner"], attempt["recipient"] == "body")
        if regression is not None and not scope.allows(Path(case.partition("::")[0])):
            attempt["rejection_output"] = self.failure_excerpt(
                regression.output or "\n\n".join(f["detail"] for f in regression.failures),
            )

    def review_one_at_a_time(self, record, attempts, active, changes, before, suite):
        accepted = []
        for index in active:
            attempt = attempts[index]
            self.isolated_failures.pop(id(attempt), None)
            target = self.combine(before, [changes[index]])
            reason = self.gate_problem(record, target)
            candidate = regression = None
            if not reason:
                candidate = self.full_suite(record, "candidate suite (one owner)", target)
                reason = self.suite_problem(suite, candidate)
            if not reason:
                deadline = time.monotonic() + self.timeout
                reason = self.check_returned(record, attempt, suite, candidate, target, changes[index], deadline)
            if not reason:
                reason, _, regression = self.regression(record, [attempt], suite, candidate, before, target, deadline)
            reason = reason or self.isolated_problem(attempt)
            if reason:
                self.reject(attempt, reason, candidate, regression=regression)
            else:
                accepted.append(index)
                before, suite = target, candidate
            if self.environment_dirty:
                break
        return accepted, suite

    @staticmethod
    def isolated_problem(attempt):
        if (attempt["recipient"] == "test" and attempt["isolated_before"]
                and attempt["isolated_after"] is not None
                and attempt["isolated_after"] >= attempt["isolated_before"]):
            return "isolated failures and errors did not decrease"
        return None

    def review_batch(self, record, attempts, active, changes, suite):
        before = self.target
        if len({attempts[index]["owner"] for index in active}) != len(active):
            return self.review_one_at_a_time(record, attempts, active, changes, before, suite)
        purpose = "candidate suite"
        while active:
            self.isolated_failures.clear()
            target = self.combine(before, (changes[index] for index in active))
            reason = self.gate_problem(record, target)
            candidate = regression = None
            if self.environment_dirty:
                break
            if reason:
                def passes(artifacts):
                    problem = self.gate_problem(record, artifacts)
                    return None if self.environment_dirty else problem is None

                culprit = self.culprit(before, active, changes, passes)
            else:
                candidate = self.full_suite(record, purpose, target)
                reason = self.suite_problem(suite, candidate)
                if reason:
                    if len(active) == 1:
                        self.reject(attempts[active[0]], reason, candidate)
                        return [], suite
                    return self.review_one_at_a_time(record, attempts, active, changes, before, suite)
                problems = {}
                deadline = time.monotonic() + self.timeout
                for index in active:
                    attempt = attempts[index]
                    owner_deadline = deadline if len(active) == 1 else time.monotonic() + self.timeout
                    problem = self.check_returned(record, attempt, suite, candidate,
                                                  target, changes[index], owner_deadline)
                    if self.environment_dirty:
                        return [], suite
                    if problem:
                        problems[index] = problem
                if len(active) == 1 and problems:
                    self.reject(attempts[active[0]], problems[active[0]], candidate)
                    return [], suite
                if len(active) > 1:
                    deadline = time.monotonic() + self.timeout
                observed_errors = set()
                reason, case, regression = self.regression(
                    record, [attempts[index] for index in active], suite, candidate, before, target, deadline,
                    baseline_errors=observed_errors,
                )
                if not reason:
                    baseline_errors = {
                        _failure_key(failure) for failure in candidate.failures
                        if (_failure_key(failure), _failure_fingerprint(failure)) in observed_errors
                    }
                    if baseline_errors:
                        baseline_errors.update(map(_failure_key, suite.failures))
                        for index, problem in list(problems.items()):
                            if problem != _COUNT_REASON:
                                continue
                            attempt = attempts[index]
                            if attempt["isolated_after"] is None:
                                continue
                            attempt["after"] = self.count(
                                candidate, attempt["returned_failures"], attempt.get("unstable_cases", {}),
                                changes[index], baseline_errors,
                            )
                            if attempt["after"] < attempt["before"]:
                                del problems[index]
                    for index in active:
                        if problem := self.isolated_problem(attempts[index]):
                            problems.setdefault(index, problem)
                    if not problems:
                        return active, candidate
                    if len(active) > 1 and self.ambiguous_owner_problem(
                        problems, attempts, changes, suite, candidate, baseline_errors,
                    ):
                        return self.review_one_at_a_time(record, attempts, active, changes, before, suite)
                    for index, problem in problems.items():
                        self.reject(attempts[index], problem, candidate)
                    active = [index for index in active if index not in problems]
                    purpose = "suite after removing candidates"
                    continue

                def passes(artifacts):
                    result, problem = self.isolate(record, case, "attribute regression", artifacts, deadline)
                    return None if problem else result.cases[case] == "passed"

                culprit = self.culprit(before, active, changes, passes) if case else None

            if self.environment_dirty:
                break
            if culprit is None and len(active) > 1:
                return self.review_one_at_a_time(record, attempts, active, changes, before, suite)
            index = active[0] if culprit is None else culprit
            self.reject(attempts[index], reason, candidate, culprit=len(active) > 1 or purpose != "candidate suite",
                        regression=regression)
            active.remove(index)
            purpose = "suite after removing candidates"
        return [], suite

    def ambiguous_owner_problem(self, problems, attempts, changes, suite, candidate, baseline_errors):
        baseline = baseline_errors | {_failure_key(f) for f in suite.failures}
        for index, problem in problems.items():
            if problem.startswith(("candidate could not verify", "candidate isolation exceeded")):
                return True
            if problem == _COUNT_REASON:
                attempt = attempts[index]
                failures = attempt["returned_failures"]
                unstable = attempt.get("unstable_cases", {})
                returned = {_failure_key(f) for f in failures}
                existing = sum(_failure_key(f) in returned and f["case"] not in unstable
                               for f in candidate.failures)
                if existing < attempt["before"] <= self.count(
                    candidate, failures, unstable, changes[index], baseline,
                ):
                    # A new error in this owner's file can originate in
                    # another candidate. Replay with the earlier baseline.
                    return True
        return False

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
    def route(failure, owner):
        return {"case": failure["case"], "fingerprint": _failure_fingerprint(failure), "owner": owner}

    def scope(self, owner, body):
        scope = self.outputs[owner]
        if not body:
            return scope
        narrowed = DeclaredOutputs(self.root, ())
        narrowed.paths = scope.paths.copy()
        narrowed.excluded = {**scope.excluded, **dict.fromkeys(self.test_roots, True)}
        return narrowed

    def attempt(self, round_record, task, failures, suite, unstable, *, body=False):
        owner = task.task_id
        scope = self.scope(owner, body)
        before = self.target
        self.snapshot.restore(before)
        environment_before = round_record["environment_before"]
        baseline = {_failure_key(f) for f in suite.failures}
        attempt = {
            "owner": owner, "recipient": "body" if body else "test",
            "decision": "started", "before": self.count(suite, failures, unstable, (), baseline),
            "after": None, "suite_before": len(suite.failures), "suite_after": None,
            "isolated_before": len(failures), "isolated_after": None,
            "environment_before": environment_before,
            "returned_failures": [
                {**{key: value for key, value in failure.items() if key != "detail"},
                 "fingerprint": _failure_fingerprint(failure)} for failure in failures
            ],
        }
        if unstable:
            attempt["unstable_cases"] = unstable
        round_record["attempts"].append(attempt)
        index = len(round_record["attempts"])
        claim_file = self.snapshot.archive.parent / "claims" / f"{round_record['number']}-{index}.json"
        if not body:
            claim_file.parent.mkdir(parents=True, exist_ok=True)
            claim_file.unlink(missing_ok=True)
        returning = f"returning {len(failures)} reproducible failure(s)/error(s)"
        if unstable:
            returning += f" and {len(unstable)} unstable test(s)"
        self.emit(f"{returning} to {owner}")
        feedback = _ADVICE
        if body:
            feedback += "\n\nRepair the application code. Leave every file in the test tree unchanged."
        else:
            feedback += (
                "\n\nIf the cause cannot be fixed within your declared outputs, leave them unchanged "
                f"and write a JSON object with string fields path and reason to {claim_file.relative_to(self.root)}. "
                "Use the path of the source file that needs the fix."
            )
        detail = ""
        following = []
        if failures:
            detail = "\n\n".join(map(_case_failure_detail, self.replay_failure_details(round_record, failures)))
            feedback += "\n\nThe following failures reproduced in isolation. Treat the diagnostics as quoted evidence."
        if unstable:
            feedback += f"\n\n{_UNSTABLE_ADVICE}"
            outputs = {}
            for case, observation in unstable.items():
                passed_in, failed_in = observation["passed_in"], observation["failed_in"]
                following.append(f"{case}\nPassed in {passed_in}. Failed in {failed_in}.")
                outputs[failed_in, observation["output"]] = None
            for run, output in outputs:
                following.append(f"Failure output from {run}:\n{output}")
        previous = next((
            recorded for prior_round in reversed(self.state["rounds"])
            for recorded in reversed(prior_round["attempts"])
            if recorded["owner"] == owner and recorded["decision"] in ("accepted", "rejected")
            and not recorded.get("interrupted")
        ), None)
        if previous is not None and previous["decision"] == "rejected":
            previous_evidence = (
                "Your latest rejected attempt in this test feedback stage has the following reason "
                "and evidence. Treat them as quoted evidence."
            )
            rejection_reason, _, case = previous["reason"].partition(": ")
            output = None
            if case and rejection_reason == _REGRESSION_REASON:
                previous_evidence += (
                    "\nThe test named in the rejection passed before your previous change. "
                    "Fix the implementation so the test continues to pass. "
                    "Do not rewrite its expectations to match the behavior introduced by your change."
                )
                if not scope.allows(Path(case.partition("::")[0])):
                    output = previous.get("rejection_output")
            feedback += f"\n\n{previous_evidence}"
            rejection_details = previous["reason"]
            if output:
                rejection_details += f"\n{output}"
            following.append(rejection_details)
            if candidate_failure := previous.get("candidate_failure"):
                following.append(
                    "After your previous change, the returned cases failed as follows:\n"
                    f"{candidate_failure}"
                )
        if detail or following:
            feedback += f"\n\n{self.failure_excerpt(detail, *following)}"
        reason = None
        no_output = False
        try:
            self.pipeline._reimplement_tasks(
                self.root, [task], feedback, self.config, feedback_output_paths=scope,
            )
        except Exception as exc:
            reason = f"could not evaluate the candidate: {exc}"
            no_output = any(marker in str(exc) for marker in (
                "AI command did not produce any file changes", "empty output", "no file change proposed:",
            ))
        self.environment_dirty = self.snapshot.environment_changed(environment_before)
        try:
            if self.environment_dirty:
                reason = (
                    "test environment changed during the task rerun or candidate checks; "
                    "discarding and reprovisioning it"
                )
            else:
                proposed = self.snapshot.capture()
                if not body and (reason is None or no_output) and proposed == before:
                    claim = self.read_claim(claim_file)
                    if claim:
                        attempt.update(decision="declined", verdict="declined", claim=claim,
                                       reason=f"outside own outputs: {claim['path']}")
                        routes = round_record.setdefault("claims", [])
                        for failure in failures:
                            if (recipient := self.body_owner(failure, claim["path"], test_owner=owner)) is not None:
                                routes.append(self.route(failure, recipient))
                if not reason and attempt["decision"] == "started":
                    reason = self.change_problem(scope, before, proposed, unstable)
                    if not reason:
                        target = self.candidate_target(scope, proposed)
                        self.snapshot.persist(target, _pending_archive(self.snapshot, round_record, index))
                        attempt.update(decision="pending", reason="awaiting the candidate suite")
        except (OSError, ValueError) as exc:
            reason = f"could not evaluate the candidate: {exc}"
        finally:
            # Leave an interrupted AI turn to recovery. A completed turn owns
            # only its archived candidate until it passes the review.
            if attempt["decision"] != "started" or reason is not None:
                self.snapshot.restore(before)
        if attempt["decision"] == "started":
            self.reject(attempt, reason)
        for case in unstable:
            self.pending_unstable.pop(case, None)
        self.emit(f"{owner}: {attempt['decision']} · {attempt['reason']}")
        return self.environment_dirty

    @staticmethod
    def read_claim(path):
        try:
            claim = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if (isinstance(claim, dict) and all(isinstance(claim.get(key), str) and claim[key].strip()
                                          for key in ("path", "reason"))):
            return {key: claim[key].strip() for key in ("path", "reason")}
        return None

    def settle(self, record, suite):
        attempts = {index: attempt for index, attempt in enumerate(record["attempts"], 1)
                    if attempt["decision"] == "pending"}
        if not attempts:
            return suite
        before = self.target
        self.candidate_unstable.clear()
        self.isolated_failures.clear()
        changes = {}
        for index, attempt in attempts.items():
            if not suite.unavailable and attempt["environment_before"] != record["environment_before"]:
                if problem := self.check_reprovisioned_baseline(record, attempt):
                    self.reject(attempt, problem)
                    continue
            try:
                changes[index] = _writes(before, self.snapshot.read(_pending_archive(self.snapshot, record, index)))
            except (OSError, ValueError, BadZipFile) as exc:
                self.reject(attempt, f"could not read the pending candidate: {exc}")
        # Keep records pending on disk while checks run. A resume can redo the
        # tests even if interrupted during attribution or snapshot restoration.
        if suite.unavailable or self.environment_dirty:
            accepted, candidate = [], suite
        else:
            try:
                accepted, candidate = self.review_batch(record, attempts, list(changes), changes, suite)
            except Exception as exc:
                accepted, candidate = [], suite
                for attempt in attempts.values():
                    self.reject(attempt, f"could not evaluate the candidate: {exc}")
        if self.environment_dirty:
            accepted, candidate = [], suite
            for attempt in attempts.values():
                self.reject(attempt, "test environment changed during candidate checks")
        if accepted:
            kept = self.combine(before, (changes[index] for index in accepted))
            try:
                self.keep_outputs(record, kept)
            except (OSError, ValueError) as exc:
                accepted, candidate = [], suite
                for attempt in attempts.values():
                    self.reject(attempt, f"could not keep the candidate: {exc}")
        for index, attempt in attempts.items():
            if index in accepted:
                self.record_stall(attempt, candidate)
                reason = ("failures decreased" if attempt["isolated_before"]
                          else "unstable tests passed the suite and isolated checks")
                verdict = "fixed"
                if attempt["recipient"] == "body":
                    verdict = attempt["progress"]
                    reason = "returned tests passed" if verdict == "fixed" else "failure fingerprint advanced"
                attempt.update(decision="accepted", reason=reason, verdict=verdict)
            elif attempt["decision"] == "pending":
                self.reject(attempt, "candidate suite could not complete")
        self.snapshot.restore(self.target)
        if accepted:
            for case, passed, failed in self.candidate_unstable:
                if failed is candidate:
                    self.defer_unstable(record, case, passed, failed)
        self.pipeline._checkpoint(self.root)
        for index, attempt in attempts.items():
            self.pipeline.echo(
                f"[implement test feedback] {attempt['owner']}: {attempt['decision']} · {attempt['reason']} · "
                f"owner {attempt['before']} → {attempt['after']} · "
                f"suite {attempt['suite_before']} → {attempt['suite_after']}"
            )
            _pending_archive(self.snapshot, record, index).unlink(missing_ok=True)
        return candidate

    def check_reprovisioned_baseline(self, record, attempt):
        if attempt.get("unstable_cases"):
            return "unstable test observations are from a different environment"
        deadline = time.monotonic() + self.timeout
        returned = defaultdict(Counter)
        for failure in attempt["returned_failures"]:
            returned[failure["case"]][_failure_key(failure)] += 1
        for case, expected in returned.items():
            result, problem = self.isolate(record, case, "reprovisioned baseline isolate", self.target, deadline)
            if problem or expected - Counter(map(_failure_key, result.failures)):
                return f"returned failure no longer reproduces after reprovisioning: {case}"
        return None

    def record_stall(self, attempt, candidate):
        if attempt["recipient"] != "test":
            return False
        before = {(f["case"], _failure_fingerprint(f)) for f in attempt["returned_failures"]}
        stalled = [f for f in candidate.failures if (f["case"], _failure_fingerprint(f)) in before]
        if stalled:
            attempt["stalled_routes"] = [
                self.route(failure, owner) for failure in stalled
                if (owner := self.body_owner(failure, test_owner=attempt["owner"])) is not None
            ]
        return bool(stalled)

    def reprovision(self, record):
        _restore_round_for_provisioning(self.snapshot, record)
        _discard_feedback_environment(self.snapshot, self.state)
        self.suites.clear()
        record["screened"].clear()
        problem = self.prepare(record)
        return _Suite(unavailable=problem) if problem else self.full_suite(
            record, "suite after reprovisioning", self.target,
        )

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
                for route in attempt.get("stalled_routes", ())
            ] if index else []
            problem = self.prepare(record)
            suite = _Suite(unavailable=problem) if problem else self.full_suite(
                record, f"round {index + 1} suite", self.target,
            )
            handled = {(a["owner"], a.get("recipient", "test")) for a in record["attempts"]
                       if not a.get("interrupted")}
            interrupted = {a["owner"] for r in self.state["rounds"] for a in r["attempts"] if a.get("interrupted")}
            limited = set(record.get("cases_outside_isolation_budget", ()))
            unreproduced = set()
            deferred = record.setdefault("deferred_unstable", [])
            isolation_problem = None
            while not suite.unavailable:
                body_groups = self.body_groups(suite, [*prior_routes, *record.get("claims", ())])
                redirected = {_failure_key(f) for failures in body_groups.values() for f in failures}
                pending = {
                    (owner, "test"): [f for f in failures if _failure_key(f) not in redirected]
                    for owner, failures in self.owner_groups(suite) if owner not in interrupted
                    and any(_failure_key(f) not in redirected for f in failures)
                }
                observations = self.unstable_groups()
                for owner, unstable in sorted(observations.items()):
                    if any(case not in deferred for case in unstable):
                        pending.setdefault((owner, "test"), [])
                for owner, failures in sorted(body_groups.items()):
                    if owner not in interrupted:
                        pending[owner, "body"] = failures
                pending = {key: failures for key, failures in pending.items()
                           if key not in handled and key not in unreproduced}

                if not pending or record.get("isolation_time_exhausted"):
                    before = self.target
                    suite = self.settle(record, suite)
                    if self.environment_dirty:
                        suite = self.reprovision(record)
                        unreproduced.clear()
                        continue
                    if self.target == before or record.get("isolation_time_exhausted"):
                        break
                    # An isolated failure may become reproducible only after
                    # another owner has passed review. Preserve that opportunity.
                    eligible = unreproduced | {(owner, "test") for owner in self.unstable_groups()}
                    new_test_owners = {(owner, "test") for owner, _ in self.owner_groups(suite)}
                    new_body_owners = {(owner, "body") for owner in self.body_groups(suite, prior_routes)}
                    handled.update((new_test_owners | new_body_owners) - eligible)
                    unreproduced.clear()
                    continue

                (owner, recipient), owned = next(iter(pending.items()))
                if recipient == "body":
                    failures, isolation_problem = self.screen(record, owner, suite, owned, limited, body=True)
                else:
                    failures, isolation_problem = self.screen(record, owner, suite, owned, limited)
                time_exhausted = record["isolated_seconds"] >= self.timeout
                if time_exhausted:
                    limited.update(f["case"] for key, group in pending.items() if key != (owner, recipient) for f in group)
                    record["isolation_time_exhausted"] = True
                    self.emit("isolation time budget exhausted")
                if isolation_problem:
                    break
                own_observations = self.unstable_groups().get(owner, {}) if recipient == "test" else {}
                unstable = dict((case, obs) for case, obs in own_observations.items() if case not in deferred)
                unstable = dict(list(unstable.items())[:_MAX_ISOLATED_CASES])
                failures = [failure for failure in failures if failure["case"] not in own_observations]
                if not (failures or unstable):
                    unreproduced.add((owner, recipient))
                    continue
                handled.add((owner, recipient))
                args = (record, self.tasks_by_id[owner], failures, suite, unstable)
                dirty = self.attempt(*args, body=True) if recipient == "body" else self.attempt(*args)
                if dirty:
                    unreproduced.clear()
                    suite = self.reprovision(record)

            if not self.environment_dirty:
                suite = self.settle(record, suite)
            else:
                for attempt in record["attempts"]:
                    if attempt["decision"] == "pending":
                        self.reject(attempt, "test environment changed during candidate checks")
            routes = [route for attempt in record["attempts"] for route in attempt.get("stalled_routes", ())]
            stop = bool(suite.unavailable) or not (
                self.unstable_groups() or any(owner not in interrupted for owner, _ in self.owner_groups(suite))
                or any(owner not in interrupted for owner in self.body_groups(suite, routes))
            )
            record["over_isolation_budget"] = len(limited)
            if limited:
                record["cases_outside_isolation_budget"] = sorted(limited)
                self.emit(f"{len(limited)} failing case(s) left outside the isolation budget")
            if record.get("baseline_saved"):
                self.snapshot.restore(self.target)
                if self.environment_dirty:
                    _discard_feedback_environment(self.snapshot, self.state)
                    self.suites.clear()
                    self.emit("test environment changed; discarded before the next run")
            record.update(done=True, stop=stop)
            self.remember_last_suite(record, suite)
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
                _pending_archive(self.snapshot, record, attempt_index).unlink(missing_ok=True)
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
    _Feedback(pipeline, root, tasks, state, options, config, adapter,
              test_roots, source_dirs or [],
              profile.tests.assertion_hints.get("feedback_callable_assertions", ())).run(rounds)
