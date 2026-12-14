"""Standalone probe loaded by the project's test interpreter."""

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import suppress
from pathlib import Path

import pytest


_UNREPORTED_LAUNCH = pytest.StashKey[Path]()
_SELECTED_PROBE = pytest.StashKey["_Probe"]()
_ENVIRONMENT_ERRNOS = {
    errno.EACCES, errno.EPERM, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EADDRINUSE,
}
_ENVIRONMENT_DIAGNOSTIC = re.compile(
    r"\b(?:EACCES|EPERM|EHOSTUNREACH|ENETUNREACH|EADDRINUSE|ERR_NETWORK_ACCESS_DENIED)\b"
)
_MISSING_IMPORT = re.compile(
    r"^\s*(?:(?:ModuleNotFoundError|ImportError): No module named |"
    r"ImportError: cannot import name ['\"][^'\"]+['\"] from (?:partially initialized module )?)"
    r"['\"]([\w.]+)['\"]",
    re.MULTILINE,
)
_CHILD_EXECUTION_ERRORS = {
    126: "test environment denied access to an executable",
    127: "test executable unavailable",
}
_SHELL_EXECUTION_ERROR = re.compile(
    r"\b(?:ba|da|z|k)?sh:[^\r\n]*?: (?P<problem>(?:command )?not found|permission denied)\b",
    re.IGNORECASE,
)


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config):
    # A compound command can hide this launch's exit status. Mark the launch
    # before conftest imports and clear it once its case report is available.
    report_dir = os.environ.get("CODD_TEST_FEEDBACK_REPORT")
    if report_dir:
        with suppress(OSError), tempfile.NamedTemporaryFile(
            dir=report_dir, prefix="unreported-", delete=False,
        ) as marker:
            early_config.stash[_UNREPORTED_LAUNCH] = Path(marker.name)
    cache_dir = os.environ.get("CODD_TEST_FEEDBACK_CACHE_DIR")
    if not cache_dir or not early_config.pluginmanager.hasplugin("cacheprovider"):
        return
    try:
        project_cache = pytest.Cache.cache_dir_from_config(early_config, _ispytest=True)
        # One private copy per configured cache: a compound command may name several.
        key = hashlib.sha256(os.fsencode(str(project_cache.resolve()))).hexdigest()[:16]
        run_cache = Path(cache_dir) / key
        if project_cache.exists() and not run_cache.exists():
            # Publish only a complete copy, including for compound test commands.
            with tempfile.TemporaryDirectory(dir=Path(cache_dir).parent) as staging:
                copied = Path(staging) / "cache"
                shutil.copytree(project_cache, copied)
                run_cache.parent.mkdir(exist_ok=True)
                if not run_cache.exists():
                    copied.rename(run_cache)
        # Pytest has no scalar ini setter. Override after reading user options.
        early_config._inicache["cache_dir"] = str(run_cache)
    except (AttributeError, OSError, TypeError, ValueError):
        # Keep using the project's cache if copying or redirecting is unavailable.
        pass


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_cmdline_main(config):
    # Parsed args are available here, before even tryfirst configure hooks.
    if os.environ["CODD_TEST_FEEDBACK_CASE"]:
        probe = _Probe()
        probe.select_case(config)
        config.stash[_SELECTED_PROBE] = probe
    yield


def pytest_configure(config):
    # Assertion rewriting also uses this setting in the exception message.
    # Change it only when replaying a case for evidence. Pytest has no scalar ini setter.
    if (os.environ.get("CODD_TEST_FEEDBACK_DETAILED") == "1"
            and config.get_verbosity(pytest.Config.VERBOSITY_ASSERTIONS) < 2):
        config._inicache["verbosity_assertions"] = "2"
    probe = config.stash.get(_SELECTED_PROBE, None)
    config.pluginmanager.register(probe or _Probe(), "codd-feedback-observer")


def _exception_children(exc):
    for cause in (exc.__cause__, exc.__context__):
        if cause is not None:
            yield cause
    # Exception groups, including the backport, expose a tuple of exceptions.
    members = getattr(exc, "exceptions", None)
    if isinstance(members, tuple):
        yield from (member for member in members if isinstance(member, BaseException))


def _exception_chain(exc, seen):
    if exc is None or id(exc) in seen:
        return
    seen.add(id(exc))
    for child in _exception_children(exc):
        yield from _exception_chain(child, seen)
    yield exc


def _tls_library_error(exc):
    # Such an error exists only after its module was loaded. Look the class up
    # there: the probe must not import a module the test run did not import.
    cls = getattr(sys.modules.get("ssl"), "SSLError", None)
    return isinstance(cls, type) and isinstance(exc, cls)


def _shell_launch_problem(output):
    # A captured diagnostic can be embedded in an assertion message or repr.
    if match := _SHELL_EXECUTION_ERROR.search(output):
        status = 126 if match["problem"].lower() == "permission denied" else 127
        return f"{_CHILD_EXECUTION_ERRORS[status]}: {match[0]}"
    return None


def _case_status(phases):
    if "failed" in phases.values():
        return "failed"
    if all(phases.get(phase) == "passed" for phase in ("setup", "call", "teardown")):
        return "passed"
    return "skipped"


class _Probe:
    def __init__(self):
        self.root = Path(os.environ["CODD_TEST_FEEDBACK_ROOT"])
        self.sources = [self.root / path for path in json.loads(os.environ["CODD_TEST_FEEDBACK_SOURCES"])]
        self.selected = os.environ["CODD_TEST_FEEDBACK_CASE"]
        excluded = os.environ.get("CODD_TEST_FEEDBACK_EXCLUDED")
        self.excluded = set(json.loads(Path(excluded).read_text(encoding="utf-8"))) if excluded else set()
        self.report_directory = Path(os.environ["CODD_TEST_FEEDBACK_REPORT"])
        self.bypassed = False
        self.all_excluded = False
        self.phases = defaultdict(dict)
        self.failures = []
        self.environment = []
        self.collection_errors = {}
        # Finished cases are journaled as they finish, and the running case is
        # published, so a launch stopped mid-case still reports what it observed.
        launch = f"{time.monotonic_ns():020d}-{os.getpid()}"
        self.journal = self.report_directory / f"journal-{launch}.jsonl"
        self.running = self.report_directory / f"running-{launch}.json"
        self.journaled = [0, 0, set()]
        self.current = None
        self.phase = None
        self.fixtures = []

    def select_case(self, config):
        filename, _, selection = self.selected.partition("::")
        target = (self.root / filename).resolve()
        cwd = config.invocation_params.dir
        for arg in config.args:
            path, _, qualifier = arg.partition("::")
            requested = (cwd / path).resolve()
            if qualifier and not (
                selection == qualifier or selection.startswith((qualifier + "::", qualifier + "["))
            ):
                continue
            if target == requested or requested.is_dir() and target.is_relative_to(requested):
                config.args[:] = [f"{target}::{selection}"]
                # Present the narrowed run as an explicit command-line selection,
                # as a developer passing the test id would see it.
                args_source = getattr(pytest.Config, "ArgsSource", None)
                if args_source is not None:
                    config.args_source = args_source.ARGS
                return True
        return False

    def pytest_sessionstart(self, session):
        if self.selected:
            # Project hooks can rewrite collection arguments after cmdline_main.
            self.bypassed = not self.select_case(session.config)

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection(self, session):
        if self.bypassed:
            # A compound command may have launches for different files. Leave
            # that launch's collection empty so it can still reach the target.
            return True
        return None

    @pytest.hookimpl(hookwrapper=True)
    def pytest_make_collect_report(self, collector):
        outcome = yield
        report = outcome.get_result()
        if not report.failed:
            return
        path = self._project_path(collector.path)
        detail = f"test collection could not complete\n{report.longrepr}"
        if path and collector.path.is_file():
            # This file has no runnable case. Keep the other files' observations.
            call = getattr(report, "call", None)
            chain = _exception_chain(call.excinfo.value, set()) if call and call.excinfo else ()
            self.collection_errors[path] = self._environment_problem(chain, str(report.longrepr)) or detail
        else:
            self.environment.append(detail)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items):
        if not self.excluded:
            return
        # Cases already observed by an earlier launch of this run.
        deselected = [item for item in items if self._case(item)[0] in self.excluded]
        if deselected:
            items[:] = [item for item in items if self._case(item)[0] not in self.excluded]
            config.hook.pytest_deselected(items=deselected)
            # Nothing left for this launch is not a failure of the command: a
            # compound command must still reach its later launches.
            self.all_excluded = not items

    def _case(self, item):
        file = self._project_path(item.path) or ""
        _, delimiter, selection = item.nodeid.partition("::")
        return (file + delimiter + selection if file else item.nodeid), file

    def _publish_phase(self, item, phase):
        # Each phase has its own clock: a slow shared setup is not charged to
        # the call of the case that happens to run first.
        self.current, file = self._case(item)
        self.phase = {"case": self.current, "file": file, "phase": phase, "since": time.monotonic()}
        self._publish()

    def _publish(self):
        # The innermost fixture being built decides: one wider than the test
        # is setup that the following cases share.
        shared = self.phase["phase"] == "setup" and bool(self.fixtures) and self.fixtures[-1] != "function"
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.report_directory, prefix="phase-", delete=False,
            ) as stream:
                json.dump({**self.phase, "shared_setup": shared}, stream)
            os.replace(stream.name, self.running)
        except OSError:
            pass

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if self.current is None:
            yield
            return
        self.fixtures.append(str(getattr(fixturedef, "scope", "function")))
        self._publish()
        try:
            yield
        finally:
            self.fixtures.pop()
            if self.current is not None:
                self._publish()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        self._publish_phase(item, "setup")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item):
        self._publish_phase(item, "call")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item, nextitem):
        self._publish_phase(item, "teardown")

    def pytest_runtest_logfinish(self, nodeid, location):
        if self.current is None:
            return
        case, self.current = self.current, None
        failures, environment, collected = self.journaled
        line = {
            "case": case, "status": _case_status(self.phases.get(case, {})),
            "failures": self.failures[failures:], "environment": self.environment[environment:],
            "collection_errors": {k: v for k, v in self.collection_errors.items() if k not in collected},
        }
        self.journaled = [len(self.failures), len(self.environment), set(self.collection_errors)]
        with suppress(OSError):
            with self.journal.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(line) + "\n")
            self.running.unlink(missing_ok=True)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        case, file = self._case(item)
        if report.failed:
            exc = call.excinfo.value if call.excinfo is not None else None
            chain = list(_exception_chain(exc, set()))
            problem = self._environment_problem(chain, report.capstdout, report.capstderr)
            if problem:
                self.environment.append(problem)
            origins, paths = self._failure_paths(chain)
            crash = getattr(report.longrepr, "reprcrash", None)
            self.failures.append({
                "case": case,
                "file": file,
                "origin": origins[0] if origins else "",
                "origins": origins,
                "paths": paths,
                "phase": report.when,
                "location": [crash.path, crash.lineno] if crash is not None else None,
                "detail": str(report.longrepr),
            })
        outcome = report.outcome if not getattr(report, "wasxfail", None) else "skipped"
        self.phases[case][report.when] = outcome

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if (self.selected or self.all_excluded) and exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
            session.exitstatus = exitstatus = pytest.ExitCode.OK
        cases = {case: _case_status(phases) for case, phases in self.phases.items()}
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.report_directory,
            prefix=f"report-{time.monotonic_ns():020d}-", suffix=".json", delete=False,
        ) as stream:
            json.dump({
                "cases": cases, "failures": self.failures, "environment": self.environment,
                "collection_errors": self.collection_errors, "exitstatus": exitstatus,
            }, stream)
        with suppress(OSError):
            self.journal.unlink(missing_ok=True)
            self.running.unlink(missing_ok=True)
        if marker := session.config.stash.get(_UNREPORTED_LAUNCH, None):
            with suppress(OSError):
                marker.unlink(missing_ok=True)

    def _project_path(self, filename):
        if str(filename).startswith("<"):
            return None
        path = Path(filename).resolve()
        if sys.prefix != sys.base_prefix and path.is_relative_to(Path(sys.prefix).resolve()):
            return None
        if "site-packages" in path.parts or "dist-packages" in path.parts:
            return None
        return path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else None

    def _project_frames(self, exc):
        paths = []
        tb = exc.__traceback__
        while tb:
            path = self._project_path(tb.tb_frame.f_code.co_filename)
            if path:
                paths.append(path)
            tb = tb.tb_next
        return paths

    def _failure_paths(self, chain):
        frames = []
        origins = {}
        for error in chain:
            paths = self._project_frames(error)
            frames.extend(paths)
            # Use the deepest project frame of each branch. Wrapping an
            # exception in the test itself doesn't make the test its origin.
            child_origins = dict.fromkeys(
                origin for child in _exception_children(error) for origin in origins.get(id(child), ())
            )
            origins[id(error)] = list(child_origins) or paths[-1:]
        return (origins[id(chain[-1])] if chain else []), list(dict.fromkeys(frames))

    def _external_import(self, module):
        top = module.split(".", 1)[0]
        return not any(
            (root / top).exists() or (root / (top + ".py")).is_file()
            for root in [self.root, *self.sources]
        )

    def _environment_problem(self, chain, *captured):
        outputs = list(captured)
        for exc in chain:
            if isinstance(exc, ModuleNotFoundError) and exc.name and self._external_import(exc.name):
                return f"external import could not be loaded: {exc}"
            if isinstance(exc, ImportError) and exc.path and not self._project_path(exc.path):
                return f"external import could not be loaded: {exc}"
            if isinstance(exc, subprocess.CalledProcessError):
                if reason := _CHILD_EXECUTION_ERRORS.get(exc.returncode):
                    return f"{reason}: {exc}"
                outputs.extend((exc.stdout, exc.stderr))
            if isinstance(exc, AssertionError) and (problem := _shell_launch_problem(str(exc))):
                return problem
            if isinstance(exc, PermissionError):
                return f"test environment denied access: {exc}"
            if not isinstance(exc, AssertionError) and _ENVIRONMENT_DIAGNOSTIC.search(str(exc)):
                return f"test environment denied access: {exc}"
            if isinstance(exc, OSError):
                # A TLS library error stores the library's own code in errno, not
                # an OS error number. Its general code has the same value as EPERM.
                if not _tls_library_error(exc) and exc.errno in _ENVIRONMENT_ERRNOS:
                    return f"test environment denied access: {exc}"
                if isinstance(exc, FileNotFoundError):
                    tb = exc.__traceback__
                    while tb:
                        if tb.tb_frame.f_globals.get("__name__") == "subprocess":
                            return f"test executable unavailable: {exc}"
                        tb = tb.tb_next
        for output in outputs:
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            if output:
                for match in _MISSING_IMPORT.finditer(output):
                    if self._external_import(match[1]):
                        return f"external import could not be loaded: {match[0].strip()}"
                if problem := _shell_launch_problem(output):
                    return problem
                if match := _ENVIRONMENT_DIAGNOSTIC.search(output):
                    return f"test environment denied access: {match[0]}"
        return None
