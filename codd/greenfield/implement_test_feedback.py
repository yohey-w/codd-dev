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

from codd.ai_invoke import observe_ai_stdout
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
_CLAIM_PREFIX = "CODD_TEST_FEEDBACK_CLAIM "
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


def _failure_fingerprint(failure):
    if "fingerprint" in failure:
        return failure["fingerprint"]
    shape = _evidence_line_shape(failure["detail"])
    return hashlib.sha256(json.dumps(shape).encode()).hexdigest()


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
        self.isolated_failures = []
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

    def full_suite(self, round_record, purpose, target, *, reuse=False):
        digest = hashlib.sha256()
        for name, entry in sorted(target.items()):
            digest.update(json.dumps((name, entry.mode, len(entry.data))).encode())
            digest.update(entry.data)
        environment = round_record["environment_before"]
        digest.update(json.dumps((self.command, str(self.cwd), self.env, environment), sort_keys=True).encode())
        key = digest.digest()
        if reuse and key in self.suites and not self.snapshot.environment_changed(environment):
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
            return []

        def signature(failure):
            return failure["phase"], tuple(_failure_origins(failure)), tuple(failure.get("location") or ())

        details = []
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

    def body_owner(self, failure, claim=None):
        file = failure["file"]
        if not self.in_test_tree(file):
            return None
        test_owners = [owner for owner, scope in self.declared.items() if scope.allows(Path(file))]
        test_owner = test_owners[0] if len(test_owners) == 1 else None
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

    def count(self, suite, owner, cases, unstable):
        return sum(
            f["case"] not in unstable and (
                f["case"] in cases or self.owner(f) == owner
                or self.outputs[owner].matches(Path(f["file"])) and bool(f["file"])
            )
            for f in suite.failures
        )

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

    @staticmethod
    def body_progress(suite, case, before):
        status = suite.cases.get(case)
        if status == "passed":
            return "fixed"
        after = {_failure_fingerprint(f) for f in suite.failures if f["case"] == case}
        if status == "failed" and before and after and before.isdisjoint(after):
            return "progressed"
        return None

    def assess(self, record, attempt, suite, failures, target):
        owner = attempt["owner"]
        body = attempt["recipient"] == "body"
        unstable = attempt.get("unstable_cases", {})
        before = self.target
        keys = {_failure_key(f) for f in failures}
        case_ids = list(dict.fromkeys(f["case"] for f in failures))
        attempt["before"] = self.count(suite, owner, case_ids, unstable)
        attempt["suite_before"] = len(suite.failures)
        attempt["isolated_before"] = len(failures)
        if reason := self.gate_problem(record, target):
            return reason, None, None

        candidate = self.full_suite(record, "candidate suite", target)
        attempt["after"] = self.count(candidate, owner, case_ids, unstable)
        attempt["suite_after"] = len(candidate.failures)
        if candidate.unavailable:
            return "candidate suite could not complete", candidate, None
        if candidate.collection_errors.keys() - suite.collection_errors.keys():
            return "candidate introduced collection errors", candidate, None
        for case in unstable:
            if candidate.cases.get(case) != "passed":
                return f"{_UNSTABLE_REASON}: {case}", candidate, None
        if list(candidate.cases.values()).count("skipped") > list(suite.cases.values()).count("skipped"):
            return "runtime skip/xfail increased", candidate, None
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
            self.isolated_failures.extend(result.failures)
            if body:
                for observed, original in ((candidate, suite.failures), (result, failures)):
                    fingerprints = {_failure_fingerprint(f) for f in original
                                    if f["case"] == case and _failure_key(f) in keys}
                    outcome = self.body_progress(observed, case, fingerprints)
                    if not outcome:
                        return f"failure fingerprint did not advance: {case}", candidate, None
                    progress.append(outcome)
            else:
                isolated_after += sum(_failure_key(f) in keys for f in result.failures)
                if candidate.cases.get(case) == "failed" and result.cases[case] == "passed":
                    self.candidate_unstable.append((case, result, candidate))

        for case in unstable:
            for _ in range(_UNSTABLE_VERIFICATION_RUNS):
                result, problem = self.isolate(record, case, "candidate unstable isolate", target, deadline)
                if problem:
                    return problem, candidate, None
                self.isolated_failures.extend(result.failures)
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

    def defer_unstable(self, record, case, passed, failed):
        deferred = record.setdefault("deferred_unstable", [])
        if case not in deferred:
            deferred.append(case)
        self.observe_unstable(record, case, passed, failed)

    def regression(self, record, attempt, suite, candidate, before, target, deadline):
        for case, status in suite.cases.items():
            if status != "passed" or candidate.cases.get(case) == "passed":
                continue
            for _ in range(_CANDIDATE_REGRESSION_RUNS):
                result, problem = self.isolate(record, case, "candidate isolate", target, deadline)
                if problem:
                    return problem, None
                if result.cases[case] == "passed":
                    if candidate.cases.get(case) == "failed":
                        self.candidate_unstable.append((case, result, candidate))
                    break
            if result.cases[case] == "passed":
                continue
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
        return None, None

    def reject(self, attempt, reason, candidate=None, *, suite=None, regression=None, screening=False):
        attempt.update(decision="rejected", reason=reason, verdict="gate rejected")
        if candidate is not None:
            cases = {f["case"] for f in attempt["returned_failures"]} | attempt.get("unstable_cases", {}).keys()
            sections = defaultdict(dict)
            for failure in (*candidate.failures, *self.isolated_failures):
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
                if screening:
                    attempt["candidate_failure_from_screening"] = True
            if self.record_stall(attempt, suite, candidate) and reason == _COUNT_REASON:
                attempt["verdict"] = "stalled"
            elif reason.startswith("failure fingerprint did not advance"):
                attempt["verdict"] = "stalled"
        _, _, case = reason.partition(": ")
        scope = self.scope(attempt["owner"], attempt["recipient"] == "body")
        if regression is not None and not scope.allows(Path(case.partition("::")[0])):
            attempt["rejection_output"] = self.failure_excerpt(
                regression.output or "\n\n".join(f["detail"] for f in regression.failures),
            )

    def screening_rejection(self, attempt, baseline, candidate):
        if attempt["recipient"] == "body":
            for case in dict.fromkeys(f["case"] for f in attempt["returned_failures"]):
                original = {_failure_fingerprint(f) for f in baseline.failures if f["case"] == case}
                if self.body_progress(candidate, case, original):
                    return None
            return "failure fingerprint did not advance in screening"
        unstable = attempt.get("unstable_cases", {})
        if any(candidate.cases.get(case) == "passed" for case in unstable):
            return None
        before = Counter(_failure_key(f) for f in attempt["returned_failures"])
        after = Counter(map(_failure_key, candidate.failures))
        cases = {case for case, _, _ in before}
        if any(candidate.cases.get(case) == "passed" for case in cases):
            return None
        known = Counter(map(_failure_key, baseline.failures))
        for key, occurrences in before.items():
            case = key[0]
            remaining = Counter({k: n for k, n in after.items() if k[0] == case})
            # A shared case may still fail in an existing phase. Replacing a
            # returned failure with a new one gives no screening signal.
            if remaining and after[key] < occurrences and remaining <= known:
                return None
        if unstable and not before:
            return f"{_UNSTABLE_REASON}: {next(iter(unstable))}"
        return _COUNT_REASON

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

    def keep_outputs(self, round_record, index, kept):
        # Commit the new target and the acceptance decision in that order.
        # An interrupted checkpoint can still use the previous target.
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
        case_ids = {f["case"] for f in failures}
        attempt = {
            "owner": owner, "recipient": "body" if body else "test",
            "decision": "started", "before": self.count(suite, owner, case_ids, unstable),
            "after": None, "suite_before": len(suite.failures), "suite_after": None,
            "isolated_before": len(failures), "isolated_after": None,
            "environment_before": environment_before, "baseline_run": suite.run_label,
            "pending_delta": True,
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
                "\n\nIf the cause cannot be fixed within your declared outputs, leave them unchanged. "
                "Report the exact case id from the diagnostics, the source file path, and the reason "
                f"on a single stdout line: {_CLAIM_PREFIX}"
                '{"case":"<case id>","path":"<source file>","reason":"<reason>"}. '
                f"You may also write the same JSON object to {claim_file.relative_to(self.root)}."
            )
        detail = ""
        following = []
        if failures:
            detail = "\n\n".join(map(_case_failure_detail, failures))
            handled = {a["owner"] for a in round_record["attempts"] if not a.get("interrupted")}
            # A candidate can change which other owners need isolation. Keep
            # their judgments in order even when this is the only pending owner.
            if self.outputs.keys() <= handled:
                replays = self.replay_failure_details(round_record, failures)
                if replays:
                    feedback += (
                        "\n\nDetailed reruns follow the original diagnostics. "
                        "Changing the assertion display can produce a different failure reason."
                    )
                    detail += "\n\n" + "\n\n".join(f"Detailed rerun: {_case_failure_detail(f)}" for f in replays)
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
        previous_feedback, evidence = self.previous_rejections(attempt, case_ids | unstable.keys())
        feedback += previous_feedback
        following.extend(evidence)
        if detail or following:
            feedback += f"\n\n{self.failure_excerpt(detail, *following)}"
        reason = None
        no_output = False
        responses = []
        try:
            with observe_ai_stdout(responses.append):
                self.pipeline._reimplement_tasks(
                    self.root, [task], feedback, self.config, feedback_output_paths=scope,
                )
        except Exception as exc:
            reason = f"could not evaluate the candidate: {exc}"
            no_output = not str(exc).startswith("AI command failed:") and any(marker in str(exc) for marker in (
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
                if not body and (reason is None or no_output) and self.only_log_appends(before, proposed):
                    claim = self.read_claim(responses, claim_file, case_ids)
                    if claim:
                        attempt.update(decision="declined", verdict="declined", claim=claim,
                                       reason=f"outside own outputs: {claim['path']}")
                        routes = round_record.setdefault("claims", [])
                        for failure in failures:
                            if failure["case"] == claim["case"]:
                                if recipient := self.body_owner(failure, claim["path"]):
                                    routes.append(self.route(failure, recipient))
                if not reason and attempt["decision"] == "started":
                    reason = self.change_problem(scope, before, proposed, unstable)
                    if not reason:
                        target = self.candidate_target(scope, proposed)
                        delta = {}
                        for path, new in _writes(before, target).items():
                            if path in before:
                                delta[f"before/{path}"] = before[path]
                            if new is not None:
                                delta[f"after/{path}"] = new
                        self.snapshot.persist(delta, _pending_archive(self.snapshot, round_record, index))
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
    def read_claim(responses, path, cases):
        lines = [line.removeprefix(_CLAIM_PREFIX) for response in responses
                 for line in response.splitlines() if line.startswith(_CLAIM_PREFIX)]
        if len(lines) > 1:
            return None
        try:
            claim = json.loads(lines[0] if lines else path.read_text())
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

    def pending_changes(self, record, index, attempt):
        entries = self.snapshot.read(_pending_archive(self.snapshot, record, index))
        if not attempt.get("pending_delta"):
            # A pre-v4 archive contains a whole tree. Extract only this owner's
            # outputs since other owners may already have been kept on resume.
            if any(previous["decision"] == "accepted" and previous["owner"] == attempt["owner"]
                   for previous in record["attempts"][:index - 1]):
                raise ValueError("cannot reapply an older candidate over this owner's accepted changes")
            scope = self.scope(attempt["owner"], attempt["recipient"] == "body")
            target = self.candidate_target(scope, entries)
            return {path: (self.target.get(path), new) for path, new in _writes(self.target, target).items()}
        before = {name.removeprefix("before/"): entry for name, entry in entries.items()
                  if name.startswith("before/")}
        after = {name.removeprefix("after/"): entry for name, entry in entries.items()
                 if name.startswith("after/")}
        return {path: (before.get(path), after.get(path)) for path in before.keys() | after.keys()}

    @staticmethod
    def apply_changes(target, changes):
        target = target.copy()
        for path, (old, new) in changes.items():
            if target.get(path) not in (old, new):
                raise ValueError(f"pending candidate conflicts with an earlier change: {path}")
            if new is None:
                target.pop(path, None)
            else:
                target[path] = new
        for path in target:
            parent, _, _ = path.rpartition("/")
            if parent and (parent not in target or not stat.S_ISDIR(target[parent].mode)):
                raise ValueError(f"pending candidate has a missing or non-directory parent: {path}")
        return target

    def screen_candidates(self, record, suite, pending):
        if record.get("screening_done"):
            return
        target = self.target
        self.isolated_failures.clear()
        try:
            for _, _, changes in pending:
                target = self.apply_changes(target, changes)
            candidate = self.run_tests(record, "screening suite", target=target)
        except (OSError, ValueError):
            # Incompatible deltas cannot be screened together. Review each separately.
            candidate = None
        finally:
            self.snapshot.restore(self.target)
        rejected = []
        if self.environment_dirty and len(pending) == 1:
            index, attempt, _ = pending[0]
            self.reject(attempt, "test environment changed during candidate checks")
            rejected.append((index, attempt))
        if (not self.environment_dirty and candidate and not candidate.unavailable
                and not candidate.unreported_launch
                and not candidate.collection_errors.keys() - suite.collection_errors.keys()):
            for index, attempt, _ in pending:
                if reason := self.screening_rejection(attempt, suite, candidate):
                    attempt["suite_after"] = len(candidate.failures)
                    attempt["after"] = self.count(candidate, attempt["owner"], self.returned_cases(attempt),
                                                  attempt.get("unstable_cases", {}))
                    self.reject(attempt, reason, candidate, suite=suite, screening=True)
                    rejected.append((index, attempt))
        record["screening_done"] = True
        self.pipeline._checkpoint(self.root)
        for index, attempt in rejected:
            self.finish_attempt(record, index, attempt)

    def finish_attempt(self, record, index, attempt):
        self.snapshot.restore(self.target)
        self.emit(
            f"[implement test feedback] {attempt['owner']}: {attempt['decision']} · {attempt['reason']} · "
            f"owner {attempt['before']} → {attempt['after']} · "
            f"suite {attempt['suite_before']} → {attempt['suite_after']}"
        )
        _pending_archive(self.snapshot, record, index).unlink(missing_ok=True)

    def settle(self, record, suite):
        pending = []
        for index, attempt in enumerate(record["attempts"], 1):
            if attempt["decision"] != "pending":
                continue
            try:
                changes = self.pending_changes(record, index, attempt)
            except (OSError, ValueError, BadZipFile) as exc:
                self.reject(attempt, f"could not read the pending candidate: {exc}")
                self.finish_attempt(record, index, attempt)
            else:
                pending.append((index, attempt, changes))
        if pending and not suite.unavailable and not self.environment_dirty:
            self.screen_candidates(record, suite, pending)
        for index, attempt, changes in pending:
            if self.environment_dirty:
                break
            if attempt["decision"] == "pending":
                suite = self.review_candidate(record, index, attempt, changes, suite)
        return suite

    def review_candidate(self, record, index, attempt, changes, suite):
        self.candidate_unstable.clear()
        self.isolated_failures.clear()
        candidate = regression = None
        reason = "candidate suite could not complete" if suite.unavailable else None
        try:
            if not reason:
                failures, reason = self.current_failures(record, attempt, suite)
            if not reason:
                target = self.apply_changes(self.target, changes)
                body = attempt["recipient"] == "body"
                reason = self.change_problem(self.scope(attempt["owner"], body), self.target, target,
                                             attempt.get("unstable_cases", {}))
                if not reason:
                    reason, candidate, regression = self.assess(record, attempt, suite, failures, target)
            if self.environment_dirty:
                reason = "test environment changed during candidate checks"
            if not reason:
                self.keep_outputs(record, index, target)
        except Exception as exc:
            reason = f"could not evaluate the candidate: {exc}"

        if reason:
            self.reject(attempt, reason, candidate, suite=suite, regression=regression)
        else:
            self.record_stall(attempt, suite, candidate)
            verdict = "fixed"
            reason = "failures decreased" if failures else "unstable tests passed the suite and isolated checks"
            if attempt["recipient"] == "body":
                verdict = attempt["progress"]
                reason = "returned tests passed" if verdict == "fixed" else "failure fingerprint advanced"
            attempt.update(decision="accepted", reason=reason, verdict=verdict)
            record["screened"].clear()
            suite = candidate
            for case, passed, failed in self.candidate_unstable:
                self.defer_unstable(record, case, passed, failed)
        self.finish_attempt(record, index, attempt)
        return suite

    def current_failures(self, record, attempt, suite):
        failures = attempt["returned_failures"]
        same_environment = attempt["environment_before"] == record["environment_before"]
        if not same_environment and attempt.get("unstable_cases"):
            return [], "unstable test observations are from a different environment"
        if same_environment and attempt.get("baseline_run") == suite.run_label:
            return failures, None
        returned = defaultdict(set)
        for failure in failures:
            returned[failure["case"]].add(_failure_key(failure))
        suite_keys = {_failure_key(failure) for failure in suite.failures}
        reproduced = []
        deadline = time.monotonic() + self.timeout
        for case, keys in returned.items():
            expected = keys & suite_keys
            if not expected:
                continue
            purpose = "baseline isolate" if same_environment else "reprovisioned baseline isolate"
            result, problem = self.isolate(record, case, purpose, self.target, deadline)
            observed = [] if problem else [f for f in result.failures if _failure_key(f) in expected]
            if not observed:
                if same_environment and not problem and result.cases[case] == "passed":
                    self.defer_unstable(record, case, result, suite)
                context = "the current baseline" if same_environment else "reprovisioning"
                return [], f"returned failure no longer reproduces after {context}: {case}"
            reproduced.extend(observed)
        if failures and not reproduced:
            return [], "returned failures no longer reproduce in the baseline suite"
        return reproduced, None

    def record_stall(self, attempt, suite, candidate):
        if attempt["recipient"] != "test" or candidate.unavailable:
            return False
        returned = {_failure_key(f) for f in attempt["returned_failures"]}
        before = {(f["case"], _failure_fingerprint(f)) for f in suite.failures if _failure_key(f) in returned}
        stalled = [f for f in candidate.failures if (f["case"], _failure_fingerprint(f)) in before]
        if stalled:
            attempt["stalled_routes"] = [
                self.route(failure, owner) for failure in stalled
                if (owner := self.body_owner(failure)) is not None
            ]
        return bool(stalled)

    def reprovision(self, record):
        _restore_round_for_provisioning(self.snapshot, record)
        _discard_feedback_environment(self.snapshot, self.state)
        self.environment_dirty = False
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
                record, f"round {index + 1} suite", self.target, reuse=True,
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

            while any(attempt["decision"] == "pending" for attempt in record["attempts"]):
                if self.environment_dirty:
                    suite = self.reprovision(record)
                suite = self.settle(record, suite)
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
