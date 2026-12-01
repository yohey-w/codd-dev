"""Python import based verification runner for repair attempts."""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import shlex
from collections import Counter
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping
import subprocess
import sys
import time
import warnings

if TYPE_CHECKING:  # import-time-free type hints (no cycle, no runtime cost)
    from codd.languages.profile import LanguageProfile
    from codd.languages.registry import AdapterRegistry, LanguageRegistry
    from codd.languages.verify_executor import VerifyExecutionResult
    from codd.languages.verify_plan import VerifyRunPlan

import yaml

from codd.ansi import strip_ansi
from codd.config import find_codd_dir, load_project_config
from codd.dag import DAG, reset_dag_cache
from codd.dag.builder import build_dag, load_dag_settings
from codd.dag.result_status import result_passed as _shared_result_passed
from codd.dag.runner import run_checks
from codd.deployment.providers import VERIFICATION_TEMPLATES
from codd.discovery import iter_source_files, scan_exclude_patterns
from codd.project_types import node_install_command
from codd.repair.history import record_full_failure
from codd.repair.schema import VerificationFailureReport, VerificationObservation
from codd.repair.test_failure_attribution import attribute_command_failure
from codd.test_detection import detect_test_command, test_evidence_environment


#: Verify's own state directory (its runner report lives here too).
_VERIFY_STATE_DIR = Path(".codd/verify")

DEFAULT_CHECKS: tuple[str, ...] = (
    # `acceptance_evidence` is amber by default (advisory mode), so adding it here
    # makes the acceptance-criteria findings VISIBLE in a plain `codd verify`
    # without failing any project that has not opted into
    # `acceptance_evidence.mode: strict`.
    "acceptance_evidence",
    "node_completeness",
    "edge_validity",
    "depends_on_consistency",
    "task_completion",
    "transitive_closure",
    "deployment_completeness",
    "user_journey_coherence",
    "environment_coverage",
)

#: FX3 execution-evidence constants.
#:
#: Source-integrity parse checks are bounded by FILE COUNT (never by language
#: subsetting): a pathological monorepo must not turn a fast deterministic
#: gate into a multi-minute scan.
SOURCE_INTEGRITY_MAX_FILES = 2000

#: Formats with a stdlib parser. Everything else (TypeScript, Go, ...) is
#: skipped on purpose — there is no in-process parser to key on, and shipping
#: per-language toolchains would violate the language-neutrality rule. Their
#: backstop is the executed test/typecheck command.
SOURCE_INTEGRITY_EXTENSIONS: tuple[str, ...] = (".py", ".json", ".yaml", ".yml", ".toml")

#: Bounded wall-clock budget for the detected/configured test + typecheck
#: commands (``verify.test_timeout_seconds``). Mirrors the existing
#: ``verify.verification_timeout`` convention used by verification-test nodes.
DEFAULT_TEST_TIMEOUT_SECONDS = 600.0

#: A harness env-provisioning step (greenfield verify barrier) may record a
#: language-NEUTRAL state artifact here: a plain list of directories to prepend to
#: the verify spawn's PATH so an unchanged bare ``argv[0]`` resolves to a binary the
#: harness materialized (e.g. a project-local interpreter). The runner reads it
#: WITHOUT learning what lives there. Absent (brownfield / other stacks / manual
#: runs) ⇒ no prepend ⇒ byte-identical to today. ``.codd/**`` is harness-owned.
_EXEC_ENV_STATE_RELPATH = ".codd/verify/exec_env.json"

#: Skip reasons that record an EXPLICIT request not to run a verification node
#: (``--runtime-skip``). Every other skip is INVOLUNTARY: the run intended to
#: verify the node and could not (a budget ran out, a precondition vanished).
#: The distinction is the whole point — a declared exclusion is a contract, an
#: involuntary skip is a hole in the evidence that looks exactly like one.
USER_REQUESTED_SKIP_REASONS: frozenset[str] = frozenset({"verification-test"})

#: Opt-in verdict rule for involuntary skips (``verify.require_complete_verification``).
#: Default OFF: a project whose budget legitimately clips a long tail keeps
#: today's behavior. Turned on, an involuntary skip is a FAILURE, because
#: "passed" then means "everything this project declared verifiable was
#: verified" instead of "nothing that happened to run said no".
REQUIRE_COMPLETE_VERIFICATION_SETTING = "require_complete_verification"

#: Run-scoped entry for the rule above (same reasoning as the timeout entries).
REQUIRE_COMPLETE_VERIFICATION_ENV_VAR = "CODD_VERIFY_REQUIRE_COMPLETE_VERIFICATION"

#: The honesty rule: a verification that verified nothing must say so.
STRUCTURAL_ONLY_WARNING = (
    "verification executed no tests/typecheck/runtime checks — structural DAG checks only. "
    "This proves document/graph coherence, NOT that the code works. "
    "Set verify.test_command (or add a detectable test setup: pytest config, package.json "
    "test script, Cargo.toml, go.mod, *.bats, Makefile test target), or set "
    "verify.allow_structural_only: true to accept structural-only verification."
)


def _go_aware_env(project_root: Path) -> dict[str, str] | None:
    """Env for running a Go project's verify commands, or ``None`` for non-Go.

    A greenfield Go output dir is frequently NOT a clean git repo (or sits under
    one with dubious ownership), so ``go build`` of a binary — including the
    ``go build`` that SUT-generated tests run as a subprocess during ``go test`` —
    fails with "error obtaining VCS status: exit status 128 / use -buildvcs=false".
    Setting ``-buildvcs=false`` (additive to ``-mod=readonly``, preserving any
    ambient GOFLAGS) makes the generated project build regardless of the harness
    dir's VCS state. Returning ``None`` for non-Go lets the caller inherit the
    ambient env unchanged.
    """
    if not (project_root / "go.mod").exists():
        return None
    env = dict(os.environ)
    flags = env.get("GOFLAGS", "").split()
    for needed in ("-mod=readonly", "-buildvcs=false"):
        if needed not in flags:
            flags.append(needed)
    env["GOFLAGS"] = " ".join(flags).strip()
    return env


@dataclass
class VerificationFailure:
    check_name: str
    source: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class VerificationResult:
    passed: bool
    failures: list[VerificationFailure] = field(default_factory=list)
    check_results: list[Any] = field(default_factory=list)
    runtime_results: list[Any] = field(default_factory=list)
    failure: VerificationFailureReport | None = None
    warnings: list[str] = field(default_factory=list)
    # ── FX3 execution evidence (additive; defaults keep old constructors valid) ──
    #: True when a test command actually ran to a captured exit status.
    tests_executed: bool = False
    #: The resolved test command (explicit config or detect_test_command), if any.
    test_command: str | None = None
    #: One-line human summary of the test run ("no test command detected",
    #: "1 passed in 0.03s", "failed (exit 1)", ...).
    tests_summary: str = ""
    #: True when a configured typecheck command actually ran.
    typecheck_executed: bool = False
    #: One-line status of the deterministic parse check over project sources
    #: ("checked N file(s)", "disabled", "N parse error(s)", "not checked").
    source_integrity: str = "not checked"
    # ── Step 6 contract-switch trace (additive; defaults keep old constructors
    #    valid). ``verify_path`` records which path produced the test verdict:
    #    "contract"        — the contract executor ran (its verdict is FINAL),
    #    "legacy_fallback" — a PRE-execution fallback to the legacy ladder fired,
    #    "legacy"          — no contract machinery was in play (the default).
    #: Which path produced the test-command verdict ("contract"/"legacy_fallback"/"legacy").
    verify_path: str = "legacy"
    #: True when a PRE-execution legacy fallback fired (never after the contract
    #: executor ran — there is no post-execution rescue). The v3.0.0 cut gates on
    #: ``fallback_used == 0``.
    fallback_used: bool = False
    #: Why the fallback fired ("no_language"/"no_verify_plan"/
    #: "missing_adapter_legacy_compatible"), else ``None``.
    fallback_reason: str | None = None
    # Additive raw observations for repair history; never change gate verdicts.
    observations: list[VerificationObservation] = field(default_factory=list)

    @property
    def executed_anything(self) -> bool:
        """Did this verification EXECUTE anything (vs. only structural checks)?

        The dogfood false-green: structural DAG checks all passed on a project
        of 10 syntactically broken files because no test/typecheck/runtime
        command ever ran and "nothing was executed" silently counted as PASS.
        Callers gate honesty on this property.
        """
        return bool(
            self.tests_executed
            or self.typecheck_executed
            or _any_runtime_executed(self.runtime_results)
        )


@dataclass
class _RuntimeVerificationState:
    identifier: str
    target: str
    project_root: Path
    source: str | None = None
    actual_check_command: str | None = None
    journey: dict[str, Any] | None = None
    steps: list[Any] = field(default_factory=list)
    cdp_browser_config: dict[str, Any] | None = None


NODE_MODULES_DIRNAME = "node_modules"


def _linked_installed_dependencies(project_root: Path) -> Path | None:
    """The project's dependency directory when it is a populated SYMLINK, else ``None``.

    Worktree- and cache-sharing workflows materialize ``node_modules`` as a LINK to
    a store outside the project instead of a real directory. Package managers
    refuse to reconcile such a tree and exit nonzero, which made the blocking
    install preflight record the whole test stage as
    ``skipped (dependency install failed)`` — a real test run silently downgraded
    to a skip, with the SHAPE of the dependency directory (link vs directory)
    nowhere in the message (issue #37).

    Anti-false-green: only a link that resolves to a directory holding at least one
    PACKAGE counts as an already-installed tree (see :func:`_has_installed_packages`).
    Dangling links, links to empty directories, and symlink loops do not count as
    installed. The caller checks whether it can install through such a link.
    """
    candidate = Path(project_root) / NODE_MODULES_DIRNAME
    try:
        if not candidate.is_symlink() or not candidate.is_dir():
            return None
        if not _has_installed_packages(candidate):
            return None
    except OSError:
        return None
    return candidate


def _has_installed_packages(tree: Path) -> bool:
    """Whether a dependency tree holds at least one real PACKAGE directory.

    "Non-empty" is too weak a test for "installed". A package manager writes its
    BOOKKEEPING independently of the packages themselves — npm's
    ``.package-lock.json`` and ``.bin/`` survive an interrupted install, a pruned
    tree, and a ``node_modules`` that never received a single package — so a
    directory that is merely non-empty can still have nothing importable in it.
    Short-circuiting the installer on that shape hands the test stage a tree that
    fails with "Cannot find module", i.e. an ENVIRONMENT fault misread as a code
    defect. A dot-prefixed entry is bookkeeping, never a package (a scoped
    ``@scope/`` directory is not dot-prefixed and counts); a loose FILE is not a
    package either.

    Cost: ``iterdir`` is lazy and this returns on the first package directory, so a
    50,000-file store is still an O(1) read.
    """
    for entry in tree.iterdir():
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_dir():
                return True
        except OSError:  # an unreadable/looping entry proves nothing — keep looking.
            continue
    return False


def _link_target_note(path: Path) -> str:
    """``node_modules -> /some/store`` for an operator-readable message."""
    try:
        return f"{NODE_MODULES_DIRNAME} -> {os.readlink(path)}"
    except OSError:
        return NODE_MODULES_DIRNAME


_SHELL_ASSIGNMENT = re.compile(r"[ \t]*[A-Za-z_][A-Za-z_0-9]*=")


def _shell_word_end(command: str, start: int) -> int:
    """Find a word boundary, respecting quotes and escapes."""
    quote = None
    index = start
    while index < len(command):
        char = command[index]
        if char == quote:
            quote = None
        elif quote == "'":
            pass
        elif char == "\\":
            index += 1
        elif quote is None:
            if char in "'\"":
                quote = char
            elif char in " \t\n;&|<>()":
                return index
        index += 1
    if quote or index > len(command):
        raise ValueError("unterminated shell word at the start of the test command")
    return len(command)


def _shell_assignment_prefix(command: str) -> str:
    """Accept fixed assignments before a direct command for asset preflight."""
    end = 0
    while assignment := _SHELL_ASSIGNMENT.match(command, end):
        end = _shell_word_end(command, assignment.end())
    prefix = command[:end]
    if "$" in prefix or "`" in prefix:
        raise ValueError("test command environment assignments contain '$' or a backtick")
    head = command[end:].lstrip(" \t")
    if head.startswith(("\n", "\r", "#", "\\\n")):
        raise ValueError("a newline or comment precedes the test command")
    if not head or head[0] in ";&|<>()":
        raise ValueError("expected a direct test command after any environment assignments")
    word = head[:_shell_word_end(head, 0)]
    if any(char in word for char in "$`\n\r"):
        raise ValueError("the test command must start with a literal executable name")
    executable, = shlex.split(word)
    if executable.rsplit("/", 1)[-1] == "env" or executable in {"command", "exec", "export", "unset"}:
        raise ValueError(f"the test command starts with an environment or shell wrapper ({executable!r})")
    return prefix


@dataclass(frozen=True)
class _TestRoute:
    plan: VerifyRunPlan | None = None
    profile: LanguageProfile | None = None
    reason: str | None = None
    failure: tuple[str | None, str, VerificationFailure] | None = None


class VerifyRunner:
    """Run CoDD verification inside the current Python process."""

    def __init__(
        self,
        project_root: Path,
        codd_yaml: Mapping[str, Any] | None,
        runtime_skip: tuple[str, ...] | list[str] | set[str] | None = None,
        *,
        language_registry: "LanguageRegistry | None" = None,
        adapter_registry: "AdapterRegistry | None" = None,
        exec_env_root: Path | None = None,
    ):
        self.project_root = Path(project_root).resolve()
        self._exec_env_root = self.project_root if exec_env_root is None else exec_env_root
        self.codd_yaml = dict(codd_yaml or {})
        self.runtime_skip = frozenset(str(item) for item in (runtime_skip or ()))
        # Contract-Kernel registries. ``None`` ⇒ the process-wide defaults
        # (``default_registry`` / ``default_adapter_registry``); they are
        # keyword-only injection seams so a hermetic test can drive the
        # contract-first verify path against a synthetic profile + fake adapter
        # WITHOUT a real go/pytest toolchain. Production never passes them.
        self._language_registry = language_registry
        self._adapter_registry = adapter_registry
        # fallback_used observability (Step 6 trace). Set by ``_run_test_command``
        # and read by ``run()`` when it builds the ``VerificationResult``.
        self._verify_path: str = "legacy"
        self._fallback_used: bool = False
        self._fallback_reason: str | None = None
        self._observations: list[VerificationObservation] = []
        # Reason the blocking install preflight did NOT run the installer, if any.
        # Surfaced on the result's warnings so a skipped install is never silent.
        self._install_preflight_note: str | None = None

    def run(self) -> VerificationResult:
        """Reset DAG state, run C1-C7 checks, then run executable verification tests.

        FX3: in addition to the structural DAG checks and verification-test
        nodes, the runner now produces EXECUTION EVIDENCE — it parse-checks
        the project sources (deterministic, no LLM), runs the configured
        typecheck command, and runs the explicit/detected test command. The
        result reports exactly what was executed so a "passed" can never
        again silently mean "nothing ran".
        """

        self._observations = []
        self._install_preflight_note = None
        self.reset_dag_cache()
        if not self._has_codd_yaml():
            return self._error_result("codd_config", f"codd.yaml not found in {self.project_root}")

        try:
            settings = self._load_settings()
            dag_settings = load_dag_settings(self.project_root, settings)
            dag = build_dag(self.project_root, dag_settings)
            check_results = run_checks(dag, self.project_root, dag_settings, check_names=DEFAULT_CHECKS)
            failures = [
                failure
                for result in check_results
                for failure in [self._failure_from_check_result(result)]
                if failure is not None
            ]
            runtime_results = self._run_verification_tests(dag, settings)
            failures.extend(
                failure
                for result in runtime_results
                for failure in [self._failure_from_runtime_result(result)]
                if failure is not None
            )
            # Anti-false-green: a skipped verification node reports neither pass
            # nor fail, so a run whose budget expired early can end with zero
            # failures while most of its evidence was never gathered. Opt-in,
            # because clipping a long tail is a legitimate policy for some
            # projects — but when it is NOT the policy, the hole must be red.
            coverage_failure = self._incomplete_verification_failure(runtime_results, settings)
            if coverage_failure is not None:
                failures.append(coverage_failure)
            # FX3 execution evidence — order: cheap deterministic parse check
            # first (names broken files even when the suite cannot start),
            # then the BLOCKING dependency-install preflight (node stacks),
            # then the configured typecheck, then the test command.
            source_integrity, integrity_failures = self._source_integrity_failures(settings)
            failures.extend(integrity_failures)
            typecheck_executed = False
            tests_executed = False
            test_command = None
            tests_summary = ""
            # #1 — BLOCKING dependency-install preflight. A node/TS build whose
            # deps are not installed cannot be typechecked or tested; an install
            # failure is an honest ``environment_build_error`` (NOT a code-repair
            # target), so we record it and SKIP typecheck/tests (running them
            # would only produce misleading "module not found" noise the engine
            # might thrash on). Non-node stacks: no-op.
            install_failure = self._run_install_preflight(settings)
            if install_failure is not None:
                failures.append(install_failure)
                cause = install_failure.details.get("skip_reason") or "dependency install failed"
                tests_summary = f"skipped ({cause})"
            else:
                typecheck_executed, typecheck_failure = self._run_typecheck_command(settings)
                if typecheck_failure is not None:
                    failures.append(typecheck_failure)
                tests_executed, test_command, tests_summary, test_failure = self._run_test_command(settings)
                if test_failure is not None:
                    failures.append(test_failure)
        except Exception as exc:  # noqa: BLE001 - verification must fail gracefully for repair loop.
            if _is_missing_expected_proof_break(exc):
                return self._warning_result("expected proof break missing; skipped proof-break verification")
            return self._error_result("verification_error", str(exc))

        result = VerificationResult(
            passed=not failures,
            failures=failures,
            check_results=check_results,
            runtime_results=runtime_results,
            failure=self._repair_failure_report(failures, dag),
            tests_executed=tests_executed,
            test_command=test_command,
            tests_summary=tests_summary,
            typecheck_executed=typecheck_executed,
            source_integrity=source_integrity,
            verify_path=self._verify_path,
            fallback_used=self._fallback_used,
            fallback_reason=self._fallback_reason,
            observations=list(self._observations),
        )
        # The honesty rule. Plain `codd verify` stays pass-WITH-WARNING by
        # default because existing brownfield/CI configurations may be
        # deliberately structural-only (doc-coherence gates with the test
        # suite run elsewhere in the pipeline); hard-failing them would break
        # every such pipeline overnight. The greenfield autopilot, by
        # contrast, is certifying a build IT produced with no human in the
        # loop — there it escalates to a stage FAILURE (see
        # greenfield/pipeline.py _default_verify_runner).
        if result.passed and not result.executed_anything and not structural_only_allowed(settings):
            result.warnings.append(STRUCTURAL_ONLY_WARNING)
        # Always-on visibility (independent of the verdict and of the opt-in
        # rule): the run states how much of what it found it actually ran.
        coverage_warning = incomplete_verification_warning(runtime_results)
        if coverage_warning is not None:
            result.warnings.append(coverage_warning)
        if self._install_preflight_note is not None:
            result.warnings.append(self._install_preflight_note)
        return result

    def reset_dag_cache(self) -> None:
        """Clear DAG cache state before rebuilding."""

        reset_dag_cache(self.project_root)

    def _has_codd_yaml(self) -> bool:
        return bool(self.codd_yaml) or find_codd_dir(self.project_root) is not None

    def _load_settings(self) -> dict[str, Any]:
        if self.codd_yaml:
            return dict(self.codd_yaml)
        return load_project_config(self.project_root)

    def _run_verification_tests(self, dag: DAG, settings: dict[str, Any]) -> list[dict[str, Any]]:
        import codd.deployment.providers.verification  # noqa: F401

        results: list[dict[str, Any]] = []
        template_settings = _verification_template_settings(settings)
        per_node_seconds = _verification_per_node_seconds(settings)
        total_seconds = _verification_total_seconds(settings)
        start = time.monotonic()
        # THIRD verify spawn surface: the harness-recorded PATH prepend (the same
        # state artifact the contract executor + evidence command use) so a bare
        # ``argv[0]`` (an unqualified interpreter/tool command) resolves against the
        # provisioned binary. Built once; None ⇒ ambient inherit (byte-identical).
        spawn_env = self._verification_spawn_env()
        for node in sorted(dag.nodes.values(), key=lambda item: item.id):
            if node.kind != "verification_test":
                continue
            if "verification-test" in self.runtime_skip:
                results.append(_skipped_result(node.id, "verification-test"))
                continue
            if total_seconds is not None and time.monotonic() - start > total_seconds:
                results.append(_skipped_result(node.id, "total_timeout_exceeded"))
                continue
            template_ref = str(node.attributes.get("template_ref") or "").strip()
            if not template_ref:
                results.append(_runtime_result(node.id, "", False, "verification template ref is missing"))
                continue
            template_cls = VERIFICATION_TEMPLATES.get(template_ref)
            if template_cls is None:
                results.append(_runtime_result(node.id, template_ref, False, "verification template is not registered"))
                continue

            toolchain_error = _runtime_toolchain_failure(template_ref, self.project_root)
            if toolchain_error:
                results.append(_runtime_result(node.id, template_ref, False, toolchain_error))
                continue

            template_config = template_settings.get(template_ref, {})
            try:
                template = _new_template(template_cls, template_config, per_node_seconds=per_node_seconds)
                state = _runtime_state(node, self.project_root, template_config)
                test_kind = str(node.attributes.get("kind") or "")
                command = template.generate_test_command(state, test_kind)
                # Run the verification command rooted at the PROJECT, not the
                # orchestrator's cwd. A node/TS runner (vitest) keys config and
                # test collection off the process working directory; executing it
                # from the CoDD install tree loads the wrong vitest.config.ts and
                # collects 0 tests (an opaque anti-false-green hard fail). The
                # ``cwd`` threads through every template's ``execute`` so this is
                # correct for vitest/playwright/curl alike. (The pytest evidence
                # path already passes ``cwd`` in ``_run_evidence_command``.)
                result = _template_execute(
                    template, command, cwd=self.project_root, env=spawn_env
                )
                passed = bool(getattr(result, "passed", False))
                output = _runtime_output(node.id, passed, getattr(result, "output", "") or "")
                results.append(
                    {
                        "check_name": "verification_test_runtime",
                        "node_id": node.id,
                        "template_ref": template_ref,
                        "command": command,
                        "passed": passed,
                        "skipped": False,
                        "output": output,
                        "duration": getattr(result, "duration", 0.0),
                    }
                )
            except subprocess.TimeoutExpired as exc:
                results.append(_runtime_result(node.id, template_ref, False, _timeout_output(node.id, exc)))
            except Exception as exc:  # noqa: BLE001 - one runtime test failure should not abort all checks.
                results.append(_runtime_result(node.id, template_ref, False, _failure_output(node.id, str(exc))))
        return results

    # ── FX3 execution evidence ──────────────────────────────

    def _source_integrity_failures(self, settings: dict[str, Any]) -> tuple[str, list[VerificationFailure]]:
        """Deterministic parse check of project sources (no LLM, no subprocess).

        Walks ``scan.source_dirs`` through the shared discovery layer and
        parses every file with a stdlib-checkable format (Python/JSON/YAML/
        TOML). One failure per broken file, each naming the file in
        ``details.failed_nodes`` so the repair loop maps it straight to the
        implementation file. This alone would have caught the dogfood
        disaster (10 broken .py files, verify green).
        """
        if _verify_setting(settings, "source_integrity", True) is False:
            return "disabled", []
        failures: list[VerificationFailure] = []
        checked = 0
        truncated = False
        for path in iter_source_files(
            self.project_root,
            source_dirs=_scan_source_dirs(settings),
            extra_excludes=scan_exclude_patterns(settings),
            extensions=SOURCE_INTEGRITY_EXTENSIONS,
        ):
            if checked >= SOURCE_INTEGRITY_MAX_FILES:
                truncated = True
                break
            checked += 1
            error = _parse_error(path)
            if error is None:
                continue
            relative = path.relative_to(self.project_root).as_posix()
            failures.append(
                VerificationFailure(
                    check_name="source_integrity",
                    source="source_integrity",
                    message=f"{relative}: {error}",
                    details={"failed_nodes": [relative], "parse_error": error},
                )
            )
        suffix = f" (bounded at {SOURCE_INTEGRITY_MAX_FILES})" if truncated else ""
        if failures:
            return f"{len(failures)} parse error(s) in {checked} file(s){suffix}", failures
        return f"checked {checked} file(s){suffix}", []

    def _run_install_preflight(self, settings: dict[str, Any]) -> VerificationFailure | None:
        """#1 — BLOCKING dependency install for a node/TS project.

        Runs the package-manager install (``npm ci`` when a lockfile exists,
        else ``npm install``; pnpm/yarn/bun honored by lockfile detection) so
        the typecheck (``tsc``) and the test runner (vitest) actually have their
        dependencies. This is DELIBERATELY a blocking verify step, NOT the
        advisory ``ensure_test_runner`` (which swallows errors): an install
        failure must surface as an honest ``environment_build_error`` and fail
        the stage, never pass green and never be handed to the code-repair
        engine. Returns a failure on nonzero exit / timeout, else ``None``.

        Gating: only for a node stack — an explicit ``project.language`` of
        ``typescript``/``node`` OR (no language declared but) a ``package.json``
        present. Non-node projects and explicitly-disabled
        (``verify.install_preflight: false``) are no-ops. No implicit global
        ``npx``: the command is the project's own package manager. A symlink to a
        populated dependency tree needs no install. For other dependency-directory
        symlinks, check that the target is inside the project before resolving the
        install command, because an installer may erase the target.
        """
        if _verify_setting(settings, "install_preflight", True) is False:
            return None
        if not self._is_node_project(settings):
            return None
        # An already-installed dependency tree reached through a LINK is a valid
        # installation, but package managers cannot reconcile it in place. Treat it
        # as installed and SKIP the installer — stating why, so the skip is never
        # mistaken for a silent pass (issue #37).
        linked = _linked_installed_dependencies(self.project_root)
        if linked is not None:
            self._install_preflight_note = (
                "dependency install skipped: "
                f"{_link_target_note(linked)} is a symlink to an existing, populated "
                "dependency tree (treated as already installed)"
            )
            return None
        dependency_dir = self.project_root / NODE_MODULES_DIRNAME
        if dependency_dir.is_symlink():
            try:
                try:
                    # Python 3.13 suppresses symlink loops in non-strict mode.
                    dependency_target = dependency_dir.resolve(strict=True)
                except (FileNotFoundError, NotADirectoryError):
                    # A missing target still has a location to check against the project root.
                    dependency_target = dependency_dir.resolve(strict=False)
            except (OSError, RuntimeError):
                dependency_target = None
            if dependency_target is None or not dependency_target.is_relative_to(
                self.project_root
            ):
                cause = (
                    "target could not be resolved"
                    if dependency_target is None
                    else "resolves outside the project root"
                )
                reason = f"dependency install refused: {NODE_MODULES_DIRNAME} symlink {cause}"
                return VerificationFailure(
                    check_name="install_preflight",
                    source="install_preflight",
                    message=f"{reason} ({_link_target_note(dependency_dir)})",
                    details={
                        "dependency_path": NODE_MODULES_DIRNAME,
                        "node_modules_is_symlink": True,
                        "skip_reason": reason,
                        "failure_class": "environment_build_error",
                        "code_addressable": False,
                    },
                )
        command = node_install_command(self.project_root)
        timeout = _install_timeout_seconds(settings)
        try:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=_go_aware_env(self.project_root),  # None → inherit ambient (non-Go)
            )
        except subprocess.TimeoutExpired:
            # The stage summary is built from ``details["skip_reason"]``; without one
            # here the timeout fell back to the generic "dependency install failed"
            # and the ``[TIMEOUT]`` marker — the word that says "a clock, not a broken
            # dependency" — survived only inside the failure message.
            timeout_reason = f"[TIMEOUT] dependency install exceeded {timeout:g}s"
            return VerificationFailure(
                check_name="install_preflight",
                source="install_preflight",
                message=f"{timeout_reason}: {command}",
                details={
                    "command": command,
                    "timeout_seconds": timeout,
                    "skip_reason": timeout_reason,
                    "failure_class": "environment_build_error",
                    "code_addressable": False,
                },
            )
        if completed.returncode == 0:
            return None
        # ANSI stripped at the capture boundary (#40) — the operator-facing tail and
        # every regex over it must see plain text.
        output = _command_output_tail(strip_ansi(completed.stdout), strip_ansi(completed.stderr))
        # Name the SHAPE of the dependency directory when it is a link: a failure
        # against a linked tree is not a dependency/network/lockfile problem, and
        # the generic message sent operators hunting the wrong cause (issue #37).
        link_path = self.project_root / NODE_MODULES_DIRNAME
        linked_cause = link_path.is_symlink()
        skip_reason = "dependency install failed"
        cause_note = ""
        if linked_cause:
            cause_note = f" [{_link_target_note(link_path)} is a symlink, not a directory]"
            skip_reason = f"dependency install failed: {NODE_MODULES_DIRNAME} is a symlink"
        return VerificationFailure(
            check_name="install_preflight",
            source="install_preflight",
            message=(
                f"dependency install failed (exit {completed.returncode}):"
                f"{cause_note} {command}\n{output}"
            ).rstrip(),
            details={
                "command": command,
                "exit_code": completed.returncode,
                "output": output,
                "node_modules_is_symlink": linked_cause,
                "skip_reason": skip_reason,
                # Honest environment failure — NOT a code-repair target.
                "failure_class": "environment_build_error",
                "code_addressable": False,
            },
        )

    def _is_node_project(self, settings: dict[str, Any]) -> bool:
        """Whether this verify stage needs the node-style dependency install + tsc.

        PROFILE-DRIVEN (Contract Kernel Cut Condition A — no language NAME literal):
        the predicate is "the DECLARED language's resolved profile needs a
        dependency-install before its static checker can run", read as the profile's
        ``typecheck`` command declaring ``requires_materialized_deps`` AND the profile
        declaring a ``toolchain.package_manager.materialize_command`` — the exact
        language-free signal the oracle's install preflight uses (v2.81:
        ``_oracle_requires_materialized_deps`` + ``_materialize_command``). This is True
        for TypeScript (``tsc`` needs ``node_modules`` → ``npm ci``) and False for
        Go/Python (Go's ``go test -run ^$`` opts OUT; Python declares no ``typecheck``
        command), so the install preflight + default ``tsc`` stay TS-effective without a
        hardcoded typescript/node language-name comparison.

        When no language is declared, fall back to the ``package.json`` FILE heuristic so
        an UN-declared node project still gets node treatment (a declared NON-matching
        language — python — is respected as a no, and contributes no package.json
        fallback).
        """
        profile = self._declared_language_profile(settings)
        if profile is not None:
            return _profile_needs_dependency_install(profile)
        # detection-zone: pragmatic manifest heuristic (Cut A = no language NAME
        # literal; this is a filename, graduates with the detection zone).
        return (self.project_root / "package.json").is_file()

    def _declared_language_profile(self, settings: dict[str, Any]) -> "LanguageProfile | None":
        """The resolved profile for ``project.language``, or ``None`` if undeclared.

        Uses the injected ``self._language_registry`` when present (hermetic tests
        drive a synthetic registry) else the process-wide default. A declared-but-
        UNKNOWN language is NOT this predicate's place to RED (``_run_test_command``
        owns that anti-false-green RED) — here it degrades to ``None`` so the node
        heuristics simply do not engage (no install preflight / no default tsc), which
        is the conservative non-node behaviour and never a silent green.
        """
        from codd.languages.contract import resolve_language_profile
        from codd.languages.registry import UnknownLanguageError

        try:
            return resolve_language_profile(settings, registry=self._language_registry)
        except UnknownLanguageError:
            return None

    def _run_typecheck_command(self, settings: dict[str, Any]) -> tuple[bool, VerificationFailure | None]:
        """Run ``verify.typecheck_command`` (or ``typecheck.command`` when
        ``typecheck.enabled``; or the node-stack default ``tsc --noEmit``).
        No command resolved → not executed."""
        command = self._resolve_typecheck_command(settings)
        if not command:
            return False, None
        executed, _summary, failure = self._run_evidence_command(
            command, settings, check_name="typecheck_command", label="typecheck command"
        )
        return executed, failure

    def _resolve_typecheck_command(self, settings: dict[str, Any]) -> str | None:
        """Explicit config first, else the node-stack default typecheck command.

        #4 — for a node-style project (and absent an explicit
        ``verify.typecheck_command`` / ``typecheck.command``), the default typecheck
        is the resolved profile's own ``typecheck`` command (TS → ``npx --no-install
        tsc --noEmit``, read from ``profile.commands['typecheck'].argv`` — NOT a
        hardcoded ``tsc`` string): a nonzero exit is a HARD verify failure (it runs as
        a normal evidence command, so the existing exit-code path classifies +
        attributes it). Gated on the PROFILE-DRIVEN node predicate + ``tsconfig.json``
        presence (its config), never a language name. Non-node stacks (Go/Python) keep
        today's behaviour (no implicit typecheck) because the predicate is False for
        them."""
        explicit = _resolve_typecheck_command(settings)
        if explicit:
            return explicit
        if _verify_setting(settings, "typecheck", None) is False:
            return None
        if self._is_node_project(settings) and (self.project_root / "tsconfig.json").is_file():
            profile = self._declared_language_profile(settings)
            command = _profile_typecheck_command(profile) if profile is not None else None
            # Undeclared node project (package.json heuristic, no profile): keep the
            # established default. A declared node profile contributes its own argv.
            return command or "npx --no-install tsc --noEmit"
        return None

    def _run_test_command(
        self, settings: dict[str, Any]
    ) -> tuple[bool, str | None, str, VerificationFailure | None]:
        route = self._resolve_test_route(settings)
        if route.reason is not None:
            return self._legacy_test_command(settings, reason=route.reason, profile=route.profile)

        self._mark_contract_path()
        if route.failure is not None:
            return (False, *route.failure)

        from codd.languages.verify_executor import execute_verify_plan

        plan = route.plan
        assert plan is not None
        started_at = datetime.now(timezone.utc).isoformat()
        result = execute_verify_plan(
            plan,
            self.project_root,
            adapter_registry=self._test_adapter_registry(),
            exec_path_prepend=self._exec_path_prepend(),
        )
        mapped = self._tuple_from_execution(plan, result)
        self._observations[-1].started_at = started_at
        return mapped

    def _test_adapter_registry(self):
        from codd.languages.registry import default_adapter_registry

        return self._adapter_registry if self._adapter_registry is not None else default_adapter_registry

    def feedback_test_command(
        self, settings: dict[str, Any],
    ) -> tuple[str | tuple[str, ...], Path, dict[str, str], float] | None:
        """The verifier's command, working directory, spawn environment, and timeout."""
        from codd.languages.verify_executor import DEFAULT_VERIFY_TIMEOUT_SECONDS

        route = self._resolve_test_route(settings)
        if route.failure is not None:
            raise ValueError(route.failure[2].message)
        if route.plan is not None:
            command = route.plan.argv
            cwd = self.project_root / (route.plan.cwd or ".")
            timeout = DEFAULT_VERIFY_TIMEOUT_SECONDS
        else:
            command = self._legacy_detected_test_command(settings, route.profile)
            cwd = self.project_root
            timeout = _test_timeout_seconds(settings)
        if not command:
            return None
        return command, cwd, self.test_command_environment(settings, include_shell_assignments=False), timeout

    def _resolve_test_route(self, settings: dict[str, Any]) -> _TestRoute:
        """Resolve and run the project's test command — CONTRACT-FIRST (Step 6).

        This is THE single live point where the Contract Kernel's anti-false-green
        verify executor enters production verify. Decision tree (in order):

        1. Resolve the language contract. A declared-but-UNKNOWN language is
           ``UnknownLanguageError`` → RED (never a fallback). A malformed language
           declaration is a broken contract even when an explicit command exists,
           so this RED is checked FIRST (before the explicit-command override).
        2. EXPLICIT author command override. An explicit ``fix.test_command`` /
           ``verify.test_command`` in codd.yaml is author intent that, in the
           legacy ladder, beats all detection (test_detection priority 1-2). It
           designates the command the author wants run AS THEIR verification — so
           routing a project with an explicit command into the PROFILE's verify
           pipeline would verify a DIFFERENT command than the author asked for
           (itself a false-green vector: "pass" the profile command while the
           author's real suite never ran). The contract's stricter observation is
           the policy for the profile-DERIVED default, not an override of an
           explicit author substitution. So an explicit command → pre-execution
           legacy fallback (reason ``explicit_test_command``); the legacy evidence
           path runs it and keeps its OWN anti-false-green guards (JS zero-collected
           hard-fail, pytest exit-5 = no-tests, nonzero/timeout = fail). Marked
           ``fallback_used=True`` so the v3.0.0 ``fallback_used == 0`` cut surfaces
           it as migration debt (not a permanent green-washing escape hatch). This
           is language-AGNOSTIC (gates on "did the author provide a command", never
           on a language name) and PRE-execution (no post-execution rescue).
        2b. Structural-only opt-out. ``verify.allow_structural_only: true`` is the
           author's explicit declaration that there is no executable verification
           (the honesty rule already honors it). Forcing the contract executor would
           run a verify command the author declared absent → pre-execution legacy
           fallback (reason ``structural_only``); like (2), an author opt-out that
           pre-empts the contract path.
        3. No ``project.language`` (contract is ``None``) → pre-execution legacy
           fallback (reason ``no_language``).
        4. No verify command in the profile (``build_verify_plan`` is ``None``) →
           pre-execution legacy fallback (reason ``no_verify_plan``).
        5. Scoped runner_report-adapter gate (NOT full ``require_complete()`` —
           other adapter kinds are unimplemented and would RED everything): if the
           plan requires a report and the runner_report adapter is unavailable,
           a ``strict`` profile → RED; a ``legacy_compatible`` profile →
           pre-execution legacy fallback (reason
           ``missing_adapter_legacy_compatible``).
        6. Otherwise run the contract executor. Its verdict is FINAL — there is
           NO post-execution legacy rescue (a contract not-green is never turned
           green by re-running the legacy ladder).
        """
        from codd.test_detection import _explicit_test_command
        from codd.languages.contract import resolve_language_contract
        from codd.languages.registry import UnknownLanguageError
        from codd.languages.verify_plan import build_verify_plan

        # (1) Resolve the language contract — a declared-unknown language is RED.
        try:
            contract = resolve_language_contract(
                settings,
                language_registry=self._language_registry,
                adapter_registry=self._adapter_registry,
            )
        except UnknownLanguageError as exc:
            return _TestRoute(failure=(
                None,
                "unknown declared language",
                VerificationFailure(
                    check_name="test_command",
                    source="test_command",
                    message=(
                        f"project.language is declared but unknown: {exc}. A declared "
                        "language with no matching profile is RED, never a silent "
                        "fallback to the legacy test ladder."
                    ),
                    details={"failure_class": "unknown_declared_language"},
                ),
            ))

        # (2) Explicit author command override (checked AFTER the unknown-language
        # RED, BEFORE all other routing). An explicit fix/verify.test_command is a
        # deliberate author substitution that the legacy ladder honors over
        # detection; the contract path would otherwise run the profile's DEFAULT
        # verify command instead — verifying something the author did not ask for.
        # Pre-execution legacy fallback; the legacy guards still prevent green-on-
        # nothing. Language-agnostic + migration debt (fallback_used=True).
        if _explicit_test_command(settings):
            return _TestRoute(reason="explicit_test_command")

        # (2b) Structural-only opt-out. ``verify.allow_structural_only: true`` is the
        # author's EXPLICIT declaration that structural DAG coherence is the whole
        # contract here and there is no executable verification (doc-only repos, or a
        # suite that runs in a separate CI stage) — already honored by
        # ``structural_only_allowed()`` / the honesty rule. Forcing the contract
        # executor on such a project would run a verify command the author declared
        # absent (a spurious not-green) and add no anti-false-green value (the honesty
        # rule is the gate whenever this opt-out is NOT set). So it is a pre-execution
        # opt-out, like the explicit-command override: route to legacy (which, with no
        # detected command, yields the structural-only result the author asked for).
        if structural_only_allowed(settings):
            return _TestRoute(
                reason="structural_only", profile=contract.profile if contract else None
            )

        # (3) No declared language → legacy fallback (the common existing case).
        if contract is None:
            return _TestRoute(reason="no_language")

        # (4) No verify command in the profile → legacy fallback.
        plan = build_verify_plan(contract)
        if plan is None:
            return _TestRoute(reason="no_verify_plan", profile=contract.profile)

        # (5) Scoped runner_report-adapter gate (NOT full require_complete()). The
        # executor reads the report via ``default_adapter_registry.get("runner_report",
        # plan.report_adapter)`` — so we gate on exactly that capability, ensuring
        # builtins are registered first. Only when the plan REQUIRES a report.
        if not _verify_report_available(plan, self._test_adapter_registry()):
            if contract.profile.strictness == "strict":
                return _TestRoute(failure=(
                    plan.command_str,
                    "required runner_report adapter unavailable (strict)",
                    VerificationFailure(
                        check_name="test_command",
                        source="test_command",
                        message=(
                            f"strict language {contract.language_id!r} declares a "
                            f"required runner_report adapter "
                            f"{plan.report_adapter!r} that is not registered — the "
                            "executor cannot observe the report, so the run cannot "
                            "be classified green (fail-closed; RED, no fallback)."
                        ),
                        details={
                            "failure_class": "missing_runner_report_adapter",
                            "report_adapter": plan.report_adapter,
                            "language": contract.language_id,
                        },
                    ),
                ))
            # legacy_compatible → pre-execution fallback (NOT a RED).
            return _TestRoute(
                reason="missing_adapter_legacy_compatible", profile=contract.profile
            )

        return _TestRoute(plan=plan)

    def _mark_contract_path(self) -> None:
        """Record that the live contract executor produced this run's test verdict."""
        self._verify_path = "contract"
        self._fallback_used = False
        self._fallback_reason = None

    def _exec_path_prepend(self) -> tuple[str, ...]:
        """Directories an upstream provisioning barrier recorded for PATH prepend.

        Reads the language-NEUTRAL state artifact (:data:`_EXEC_ENV_STATE_RELPATH` — a
        plain ``{"path_prepend_dirs": [...]}``) and returns ONLY the entries that are
        real absolute directories right now. Best-effort: no artifact / unreadable /
        none valid → empty tuple → the spawn env stays byte-identical (the brownfield,
        other-language, or manual case). The runner never learns WHAT lives in those
        dirs — it forwards them to the language-free executor / evidence spawn, which
        prepends them so an unchanged bare ``argv[0]`` resolves there. A forged
        artifact pointing at a non-existent dir is dropped here (existence check),
        so it can never silently redirect a spawn.
        """
        state_file = self._exec_env_root / _EXEC_ENV_STATE_RELPATH
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ()
        dirs = raw.get("path_prepend_dirs") if isinstance(raw, Mapping) else None
        if not isinstance(dirs, list):
            return ()
        return tuple(
            d
            for d in (str(x) for x in dirs)
            if d and os.path.isabs(d) and os.path.isdir(d)
        )

    def _verification_spawn_env(self) -> dict[str, str] | None:
        """Spawn env for the verification-template surface, or None to inherit ambient.

        The THIRD verify spawn surface — ``template.execute`` (a template that runs
        an unqualified interpreter/tool command) — must resolve an unchanged bare
        ``argv[0]`` the SAME way the contract executor (:meth:`execute_verify_plan`)
        and the evidence command (:meth:`_run_evidence_command`) already do: against
        the harness-provisioned binary recorded in the language-neutral state
        artifact. Mirrors that PATH prepend via the shared :meth:`_exec_path_prepend`.
        No prepend dirs (brownfield / other language / manual) ⇒ None ⇒ the template
        inherits the ambient environment, byte-identically to before. Unlike the
        evidence path this adds ONLY the prepend (no toolchain-specific env flags): a
        verification template has never received those, so the env stays an ambient
        copy plus the prepend and nothing else.
        """
        prepend = self._exec_path_prepend()
        if not prepend:
            return None
        env = dict(os.environ)
        env["PATH"] = os.pathsep.join([*prepend, env.get("PATH", "")])
        return env

    def test_command_environment(
        self, settings: dict[str, Any], *, include_shell_assignments: bool = True,
    ) -> dict[str, str]:
        """Environment for a preflight command that must see the same assets as tests."""
        from codd.languages.contract import resolve_language_contract
        from codd.languages.registry import default_adapter_registry
        from codd.languages.verify_executor import verify_command_env
        from codd.languages.verify_plan import build_verify_plan
        from codd.test_detection import _explicit_test_command

        command = _explicit_test_command(settings)
        if command is not None and include_shell_assignments:
            prefix = _shell_assignment_prefix(command)
            if prefix and os.name == "posix":
                # Run only the assignment prefix, through the same shell and
                # provisioned PATH as the test. The verifier's command stays untouched.
                probe = shlex.join((
                    sys.executable, "-I", "-S", "-c",
                    "import json, os; print(json.dumps(dict(os.environ)))",
                ))
                try:
                    completed = self._run_evidence_subprocess(
                        f"{prefix} {probe}", timeout=_test_timeout_seconds(settings), test_evidence=True,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise ValueError(
                        f"evaluating the test command's leading environment assignments exceeded {exc.timeout:g}s"
                    ) from exc
                if completed.returncode:
                    raise ValueError("could not evaluate the test command's leading environment assignments")
                return json.loads(completed.stdout)
        if not command and not structural_only_allowed(settings):
            contract = resolve_language_contract(
                settings, language_registry=self._language_registry, adapter_registry=self._adapter_registry,
            )
            plan = build_verify_plan(contract) if contract is not None else None
            registry = self._adapter_registry if self._adapter_registry is not None else default_adapter_registry
            if plan is not None and (
                contract.profile.strictness == "strict" or _verify_report_available(plan, registry)
            ):
                return verify_command_env(plan.env, self._exec_path_prepend())
        return test_evidence_environment(self._evidence_spawn_env())

    def _evidence_spawn_env(self) -> dict[str, str] | None:
        env = _go_aware_env(self.project_root)
        prepend = self._exec_path_prepend()
        if prepend:
            env = dict(env if env is not None else os.environ)
            env["PATH"] = os.pathsep.join([*prepend, env.get("PATH", "")])
        return env

    def _run_evidence_subprocess(
        self, command: str, *, timeout: float, test_evidence: bool = False,
    ) -> subprocess.CompletedProcess:
        # The same provisioned environment applies to the verifier and its preflight.
        env = self._evidence_spawn_env()
        if test_evidence:
            env = test_evidence_environment(env)
        return subprocess.run(
            command, shell=True, cwd=self.project_root, capture_output=True,
            text=True, timeout=timeout, env=env,
        )

    def _legacy_test_command(
        self, settings: dict[str, Any], *, reason: str, profile: LanguageProfile | None = None
    ) -> tuple[bool, str | None, str, VerificationFailure | None]:
        """PRE-execution legacy fallback — the original detect+run test ladder.

        Used ONLY before the contract executor runs (an explicit author command /
        structural-only opt-out / no language / no verify plan / legacy_compatible
        profile with a missing runner_report adapter). Records the fallback trace so
        the v3.0.0 cut can gate on ``fallback_used == 0``. There is deliberately NO
        post-execution variant: once the contract executor has run, its verdict is
        final.
        """
        self._verify_path = "legacy_fallback"
        self._fallback_used = True
        self._fallback_reason = reason
        command = self._legacy_detected_test_command(settings, profile)
        if not command:
            return False, None, "no test command detected", None
        executed, summary, failure = self._run_evidence_command(
            command, settings, check_name="test_command", label="test command"
        )
        return executed, command, summary, failure

    def _legacy_detected_test_command(
        self, settings: dict[str, Any], profile: LanguageProfile | None,
    ) -> str | None:
        command = detect_test_command(self.project_root, config=settings)
        if command and profile is not None:
            runner = command.split(maxsplit=1)[0]
            launcher = profile.test_runner_argv(runner)
            if len(launcher) > 1:
                return f"{shlex.join(launcher[:-1])} {command}"
        return command

    def _tuple_from_execution(
        self, plan: "VerifyRunPlan", result: "VerifyExecutionResult"
    ) -> tuple[bool, str | None, str, VerificationFailure | None]:
        """Map a :class:`VerifyExecutionResult` to the ``_run_test_command`` 4-tuple.

        The anti-false-green mapping — only ``PASS`` is green; every other class is
        a failure, and ``TOOL_MISSING`` additionally did NOT execute:

        * ``PASS``        → ``(True,  cmd, detail, None)``.
        * ``TOOL_MISSING``→ ``(False, cmd, detail, FAILURE)`` — never ran AND a
          failure (so it can never count as green-on-nothing).
        * any other not-green (FAIL / ZERO_TESTS / REPORT_MISSING /
          REPORT_UNREADABLE / SCOPE_MISSING) → ``(True, cmd, detail, FAILURE)`` —
          it executed; it is a failure.
        """
        from codd.languages.verify_plan import VerifyClass

        command = plan.command_str
        timed_out = result.returncode is None and "timed out after" in result.detail
        self._observations.append(VerificationObservation(
            check_name="test_command", command=command,
            cwd=str(self.project_root / plan.cwd if plan.cwd else self.project_root),
            executed=result.returncode is not None or timed_out, exit_code=result.returncode,
            timed_out=timed_out, finished_at=datetime.now(timezone.utc).isoformat(),
            verdict="pass" if result.verify_class is VerifyClass.PASS else result.verify_class.value.lower(),
            stdout=result.stdout, stderr=result.stderr,
            report=asdict(result.execution) if result.execution is not None else None,
        ))
        if result.verify_class is VerifyClass.PASS:
            return True, command, result.detail, None

        # F7b — evidence-complete the contract path. The parsed RunnerExecution
        # carries FILE-level signals but NO assertion text, so historically this
        # failure shipped a bare ``result.detail`` and the RCA hallucinated
        # ("skipped/todo", "fixture I/O"). Surface (1) the per-test-FILE failure
        # entries from ``result.execution`` and (2) the executor's captured
        # stdout/stderr (windowed) — the actual assertion text — so the repair
        # engine localizes from real evidence.
        details: dict[str, Any] = {
            "command": command,
            "verify_class": result.verify_class.value,
            "verify_path": "contract",
            "returncode": result.returncode,
            # The contract executor's verdict class is authoritative for routing
            # (T1 keys on it); B0's finer sub-class rides ``failure_diagnosis``.
            "failure_class": "verify_contract_not_green",
        }
        failed_files = sorted(getattr(result.execution, "executed_failed_files", ()) or ()) if result.execution else []
        message_lines = [result.detail]
        if failed_files:
            details["failed_test_files"] = failed_files
            message_lines.append(
                "failed/skipped test file(s): [" + ", ".join(failed_files) + "]"
            )
        captured = self._test_failure_excerpt(_captured_test_output(result.stdout, result.stderr))
        if captured:
            details["output"] = captured
            # The parsed report has no assertion text; the captured output does.
            message_lines.append(captured)
        message = "\n".join(line for line in message_lines if line)
        # Attribution as READ-ONLY evidence (F3) — populates ``evidence_nodes`` +
        # per-path ``attribution`` + a diagnosis WITHOUT overwriting the contract
        # verdict class / code-addressability (that would flip the T1 routing class
        # and hand the engine an inferred source target the contract path
        # deliberately withholds). Best-effort; never aborts verify.
        self._attach_contract_failure_evidence(
            details, command, strip_ansi(result.stdout), strip_ansi(result.stderr)
        )

        failure = VerificationFailure(
            check_name="test_command",
            source="test_command",
            message=message,
            details=details,
        )
        if result.verify_class is VerifyClass.TOOL_MISSING:
            # Did not run AND is a failure — never green.
            return False, command, result.detail, failure
        # FAIL / ZERO_TESTS / REPORT_MISSING / REPORT_UNREADABLE / SCOPE_MISSING:
        # the command executed and the observation is not-green.
        return True, command, result.detail, failure

    def _test_failure_excerpt(self, output: str) -> str:
        # Verify's own state directory (next to its runner report), not the repair
        # history: a verify that never opens a repair session leaves no history.
        return _failure_evidence_excerpt(self.project_root, _VERIFY_STATE_DIR, output)

    def _attach_contract_failure_evidence(
        self, details: dict[str, Any], command: str, stdout: str | None, stderr: str | None
    ) -> None:
        """F7b — fold READ-ONLY B0 attribution EVIDENCE into a contract failure.

        Runs the shared B0 attribution (:func:`attribute_command_failure`) over the
        executor's captured output and threads its ``evidence_nodes`` (the failing
        test files), per-path ``attribution``, and ``failure_diagnosis`` into
        ``details`` — the same F3 evidence the legacy path already gets. It does NOT
        overwrite ``failure_class`` / ``code_addressable`` / ``failed_nodes``: the
        contract executor's verdict (``verify_contract_not_green``) is authoritative
        for routing (F7 T1 depends on it), and the contract path deliberately does
        not hand the engine an import-inferred source EDIT target. Best-effort: any
        parser error leaves ``details`` unchanged.
        """
        full_output = "\n".join(part for part in (stdout, stderr) if part)
        if not full_output.strip():
            return
        try:
            attribution = attribute_command_failure(
                command=command,
                output=full_output,
                project_root=self.project_root,
                check_name="test_command",
            )
        except Exception:  # noqa: BLE001 — attribution must never abort verify.
            return
        if attribution is None:
            return
        if attribution.diagnosis:
            details["failure_diagnosis"] = attribution.diagnosis
        if attribution.attributed:
            details["attribution"] = [
                {"path": item.path, "provenance": item.provenance, "editable": item.editable}
                for item in attribution.attributed
            ]
        evidence_nodes = attribution.evidence_nodes
        if evidence_nodes:
            details["evidence_nodes"] = evidence_nodes

    def _run_evidence_command(
        self,
        command: str,
        settings: dict[str, Any],
        *,
        check_name: str,
        label: str,
    ) -> tuple[bool, str, VerificationFailure | None]:
        """Run one evidence command with the bounded verify timeout.

        Returns ``(executed, summary, failure)``. ``executed`` is True when
        the command actually ran (even when it failed or timed out — an
        observed failure IS execution evidence; only "never ran" is not).
        """
        timeout = _test_timeout_seconds(settings)
        is_test_command = check_name == "test_command"
        observation = VerificationObservation(check_name, command, str(self.project_root), False,
                                              started_at=datetime.now(timezone.utc).isoformat())
        self._observations.append(observation)
        try:
            completed = self._run_evidence_subprocess(command, timeout=timeout, test_evidence=is_test_command)
        except subprocess.TimeoutExpired as exc:
            observation.executed = True
            observation.timed_out = True
            observation.verdict = "timeout"
            observation.stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout or ""
            observation.stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr or ""
            message = f"[TIMEOUT] {label} exceeded {timeout:g}s: {command}"
            details = {"command": command, "timeout_seconds": timeout}
            if is_test_command:
                output = self._test_failure_excerpt(_captured_test_output(observation.stdout, observation.stderr))
                if output:
                    message += f"\n{output}"
                    details["output"] = output
            return (
                True,
                f"timed out after {timeout:g}s",
                VerificationFailure(
                    check_name=check_name,
                    source=check_name,
                    message=message,
                    details=details,
                ),
            )
        finally:
            observation.finished_at = datetime.now(timezone.utc).isoformat()
        observation.executed = True
        observation.exit_code = completed.returncode
        # Sanitize at the capture boundary. Everything downstream — the
        # zero-tests markers, the JS "tests ran" regex, and the B0 failure
        # attributor — is a regex over this text, and a colouring runner
        # (``FORCE_COLOR``, a PTY, ``--color=yes`` in addopts) makes all of them
        # miss. See :mod:`codd.ansi`.
        stdout = strip_ansi(completed.stdout)
        stderr = strip_ansi(completed.stderr)
        observation.stdout = stdout
        observation.stderr = stderr
        observation.verdict = "fail" if completed.returncode else "command_pass"
        full_output = "\n".join(part for part in (stdout, stderr) if part)
        # ANTI-FALSE-GREEN (#4): a JS test runner (vitest/jest/playwright) that
        # collected/ran ZERO tests is a HARD FAIL even on exit 0 — these runners
        # exit 0 with "No test files found" / "No tests found", which must never
        # pass as green-on-nothing. Checked BEFORE the exit-0 success path.
        if _js_test_runner_collected_zero(command, full_output):
            observation.verdict = "zero_tests"
            output = self._test_failure_excerpt(full_output) if is_test_command else _command_output_tail(stdout, stderr)
            message = (
                f"{label} collected/ran 0 tests (no test files / no tests found): {command}\n"
                f"{output}"
            ).rstrip()
            return (
                True,
                f"{label} collected 0 tests (hard fail)",
                VerificationFailure(
                    check_name=check_name,
                    source=check_name,
                    message=message,
                    details={
                        "command": command,
                        "exit_code": completed.returncode,
                        "output": output,
                        "failure_class": "harness_contract_violation",
                        "executed_test_count": 0,
                    },
                ),
            )
        if completed.returncode == 0:
            # Legacy commands expose only an exit status, not test-ID coverage.
            # A typecheck command pass is an actual check pass; a test command's
            # unknown collection/skip coverage must not resolve a prior test NG.
            if check_name != "test_command":
                observation.verdict = "pass"
            return True, _last_line(stdout) or "passed", None
        if completed.returncode == 5 and "pytest" in command:
            observation.verdict = "zero_tests"
            # pytest exit code 5 = "no tests collected": the runner started
            # but nothing was executed, which must NOT count as evidence.
            # Keyed on the command string the detector itself emits.
            return False, f"{label} collected no tests (pytest exit code 5)", None
        output = self._test_failure_excerpt(full_output) if is_test_command else _command_output_tail(stdout, stderr)
        message = f"{label} failed (exit {completed.returncode}): {command}\n{output}".rstrip()
        details: dict[str, Any] = {
            "command": command,
            "exit_code": completed.returncode,
            "output": output,
        }
        # B0 — classify + attribute the failure to concrete project files so it
        # gets a NON-EMPTY failed_nodes and becomes addressable by the repair
        # engine (instead of falling through to "unrepairable"). Parsing runs
        # over the FULL captured output (not the truncated tail) so every FAILED
        # / traceback line is visible. A failure here must never abort verify.
        self._attach_failure_attribution(details, command, completed, check_name)
        return (
            True,
            f"failed (exit {completed.returncode})",
            VerificationFailure(
                check_name=check_name,
                source=check_name,
                message=message,
                details=details,
            ),
        )

    def _attach_failure_attribution(
        self,
        details: dict[str, Any],
        command: str,
        completed: "subprocess.CompletedProcess[str]",
        check_name: str,
    ) -> None:
        """Run B0 attribution and fold the result into ``details`` in place.

        Populates ``failed_nodes`` (EDITABLE source/config targets only),
        ``evidence_nodes`` (read-only failing test files), ``failure_class``,
        ``code_addressable``, ``failure_diagnosis`` and a per-path ``attribution``
        (path/provenance/editable) so the repair loop can engage on editable
        targets while never being handed a test file to neuter. Best-effort: any
        parser error leaves ``details`` unchanged.
        """
        try:
            full_output = "\n".join(
                part
                for part in (strip_ansi(completed.stdout), strip_ansi(completed.stderr))
                if part
            )
            attribution = attribute_command_failure(
                command=command,
                output=full_output,
                project_root=self.project_root,
                check_name=check_name,
            )
        except Exception:  # noqa: BLE001 - attribution must never abort verify.
            return
        if attribution is None:
            return
        details["failure_class"] = attribution.failure_class
        details["code_addressable"] = attribution.code_addressable
        if attribution.diagnosis:
            details["failure_diagnosis"] = attribution.diagnosis
        if attribution.attributed:
            details["attribution"] = [
                {"path": item.path, "provenance": item.provenance, "editable": item.editable}
                for item in attribution.attributed
            ]
        # failed_nodes carries EDITABLE targets only (consumed downstream as
        # patch candidates). Read-only test evidence goes to evidence_nodes so
        # the RCA has context but the engine cannot patch it.
        failed_nodes = attribution.failed_nodes
        if failed_nodes:
            details["failed_nodes"] = failed_nodes
        evidence_nodes = attribution.evidence_nodes
        if evidence_nodes:
            details["evidence_nodes"] = evidence_nodes

    def _failure_from_check_result(self, result: Any) -> VerificationFailure | None:
        if _result_passed(result) or _result_severity(result) != "red":
            return None
        details = _plain_data(result)
        return VerificationFailure(
            check_name=str(details.get("check_name") or result.__class__.__name__),
            source="dag_check",
            message=_result_message(details),
            details=details,
        )

    def _failure_from_runtime_result(self, result: dict[str, Any]) -> VerificationFailure | None:
        if result.get("passed") is not False:
            return None
        details = dict(result)
        # Attribute the runtime command failure the SAME way the evidence path does
        # (:meth:`_attach_failure_attribution`), so an env-shaped failure on this
        # THIRD spawn surface carries a failure_class / code_addressable the
        # repairability classifier can act on deterministically — instead of an
        # unclassified dict that can be force-routed to the engine and thrashed.
        # Unrecognized commands (curl / cdp) carry no attribution.
        command = str(result.get("command") or "")
        if command:
            attribution = attribute_command_failure(
                command=command,
                output=strip_ansi(str(result.get("output") or "")),
                project_root=self.project_root,
                check_name="verification_test_runtime",
            )
            if attribution is not None:
                details["failure_class"] = attribution.failure_class
                details["code_addressable"] = attribution.code_addressable
                if attribution.diagnosis:
                    details["failure_diagnosis"] = attribution.diagnosis
        output = self._test_failure_excerpt(str(result.get("output") or ""))
        if output:
            details["output"] = output
        return VerificationFailure(
            check_name="verification_test_runtime",
            source="verification_test_runtime",
            message=output or "verification test failed",
            details=details,
        )

    def _incomplete_verification_failure(
        self, runtime_results: list[Any], settings: dict[str, Any]
    ) -> VerificationFailure | None:
        # Resolved FIRST and unconditionally: a malformed run-scoped value must
        # be reported even on a run with nothing to skip, or an operator who
        # believes the rule is armed gets a green that never evaluated it.
        required = require_complete_verification(settings)
        counts = involuntary_skips(runtime_results)
        if not counts or not required:
            return None
        skipped_nodes = [
            _result_node_id(item)
            for item in runtime_results
            if (reason := _skip_reason(item)) is not None and reason not in USER_REQUESTED_SKIP_REASONS
        ]
        return VerificationFailure(
            check_name="verification_coverage",
            source="verification_coverage",
            message=(
                _incomplete_verification_summary(runtime_results, counts)
                + f". verify.{REQUIRE_COMPLETE_VERIFICATION_SETTING} is on: an unexplained "
                "gap in the evidence is a failure, not a pass."
            ),
            details={
                "skip_reasons": dict(sorted(counts.items())),
                "skipped_nodes": skipped_nodes,
                # ``failed_nodes`` is the key the repair/report path reads; the
                # skipped nodes ARE the actionable set here.
                "failed_nodes": skipped_nodes,
                "code_addressable": False,
                "failure_class": "environment_build_error",
            },
        )

    def _error_result(self, check_name: str, message: str) -> VerificationResult:
        failure = VerificationFailure(check_name=check_name, source="verify_runner", message=message)
        return VerificationResult(
            passed=False,
            failures=[failure],
            failure=self._repair_failure_report([failure], None),
            observations=list(self._observations),
        )

    def _warning_result(self, message: str) -> VerificationResult:
        warnings.warn(message, RuntimeWarning, stacklevel=2)
        return VerificationResult(passed=True, warnings=[message], observations=list(self._observations))

    def _repair_failure_report(
        self,
        failures: list[VerificationFailure],
        dag: DAG | None,
    ) -> VerificationFailureReport | None:
        if not failures:
            return None
        failure_class, code_addressable = _aggregate_attribution(failures)
        return VerificationFailureReport(
            check_name=failures[0].check_name,
            failed_nodes=_failed_nodes(failures),
            error_messages=[failure.message for failure in failures],
            dag_snapshot=_dag_snapshot(dag),
            timestamp=datetime.now(timezone.utc).isoformat(),
            failure_class=failure_class,
            code_addressable=code_addressable,
            evidence_nodes=_evidence_nodes(failures),
        )


def _verify_report_available(plan: VerifyRunPlan, registry: AdapterRegistry) -> bool:
    if not plan.report_required:
        return True
    from codd.languages.builtin_adapters import ensure_builtin_adapters_registered

    ensure_builtin_adapters_registered(registry)
    return plan.report_adapter is not None and registry.get("runner_report", plan.report_adapter) is not None


def run_standalone_verify(
    project_root: Path,
    codd_yaml: Mapping[str, Any] | None = None,
    runtime_skip: tuple[str, ...] | list[str] | set[str] | None = None,
) -> VerificationResult:
    """Run verification through the in-process runner."""

    root = Path(project_root).resolve()
    if codd_yaml is None:
        try:
            codd_yaml = load_project_config(root)
        except (FileNotFoundError, ValueError):
            codd_yaml = {}
    return VerifyRunner(root, codd_yaml, runtime_skip=runtime_skip).run()


def rerun_verification_tests(project_root: Path, failures: list[VerificationFailure]) -> bool:
    """Replay recorded runtime commands with the verifier's template and spawn settings."""
    import codd.deployment.providers.verification  # noqa: F401

    runner = VerifyRunner(project_root, None)
    try:
        settings = runner._load_settings()
        template_settings = _verification_template_settings(settings)
        per_node_seconds = _verification_per_node_seconds(settings)
        spawn_env = runner._verification_spawn_env()
    except (OSError, ValueError, yaml.YAMLError):
        return False

    all_passed = True
    for failure in failures:
        template_ref = failure.details.get("template_ref")
        try:
            template = _new_template(
                VERIFICATION_TEMPLATES[template_ref],
                template_settings.get(template_ref, {}),
                per_node_seconds=per_node_seconds,
            )
            result = _template_execute(
                template, failure.details["command"], cwd=runner.project_root, env=spawn_env
            )
            all_passed = bool(getattr(result, "passed", False)) and all_passed
        except Exception:  # noqa: BLE001 - a runtime execution error is a failed confirmation.
            all_passed = False
    return all_passed


def _skip_reason(result: Any) -> str | None:
    """The recorded skip reason of a runtime result, or ``None`` if it ran."""
    if isinstance(result, Mapping):
        skipped = result.get("skipped")
        reason = result.get("skip_reason")
    else:
        skipped = getattr(result, "skipped", None)
        reason = getattr(result, "skip_reason", None)
    if not skipped:
        return None
    text = str(reason or "").strip()
    return text or "skipped"


def _result_node_id(result: Any) -> str:
    if isinstance(result, Mapping):
        return str(result.get("node_id") or "")
    return str(getattr(result, "node_id", "") or "")


def involuntary_skips(runtime_results: list[Any]) -> dict[str, int]:
    """Count runtime results skipped for a reason nobody asked for, by reason."""
    counts: dict[str, int] = {}
    for result in runtime_results or []:
        reason = _skip_reason(result)
        if reason is None or reason in USER_REQUESTED_SKIP_REASONS:
            continue
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def _incomplete_verification_summary(runtime_results: list[Any], counts: Mapping[str, int]) -> str:
    total = len(runtime_results or [])
    skipped = sum(counts.values())
    executed = total - sum(1 for item in runtime_results or [] if _skip_reason(item) is not None)
    breakdown = ", ".join(f"{reason}={count}" for reason, count in sorted(counts.items()))
    return (
        f"{skipped} of {total} verification node(s) were skipped without being asked to "
        f"({breakdown}); only {executed} actually executed"
    )


def incomplete_verification_warning(runtime_results: list[Any]) -> str | None:
    """The always-on honesty line for involuntary skips, or ``None``.

    Visibility is not a behavior change, so this is NOT opt-in: a run that
    could not verify most of what it found says so out loud whatever its
    verdict. Only the VERDICT consequence is gated
    (:func:`require_complete_verification`).
    """
    counts = involuntary_skips(runtime_results)
    if not counts:
        return None
    return (
        _incomplete_verification_summary(runtime_results, counts)
        + ". A verdict computed from a fraction of the verification nodes is not "
        "evidence about the rest. Raise the budget for this run "
        f"({_VERIFICATION_TIMEOUT_ENV_VARS['total_seconds']}) or set "
        f"verify.{REQUIRE_COMPLETE_VERIFICATION_SETTING}: true to make this state fail."
    )


def require_complete_verification(settings: Mapping[str, Any] | None) -> bool:
    """``verify.require_complete_verification`` — opt in to the coverage verdict.

    Off by default (F6: a new setting never silently changes an existing
    project). The run-scoped environment entry wins, so the rule can be
    demanded for one run without editing — and re-hashing — committed config.
    """
    override = _bool_env_override(REQUIRE_COMPLETE_VERIFICATION_ENV_VAR)
    if override is not None:
        return override
    return _verify_setting(dict(settings or {}), REQUIRE_COMPLETE_VERIFICATION_SETTING, False) is True


_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def _bool_env_override(env_name: str) -> bool | None:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return None
    text = raw.strip().lower()
    if text in _TRUE_ENV_VALUES:
        return True
    if text in _FALSE_ENV_VALUES:
        return False
    raise ValueError(
        f"{env_name} must be one of {sorted(_TRUE_ENV_VALUES | _FALSE_ENV_VALUES)} (got {raw.strip()!r})"
    )


def structural_only_allowed(settings: Mapping[str, Any] | None) -> bool:
    """``verify.allow_structural_only`` — the explicit opt-out of the honesty rule.

    A project that sets this declares "structural DAG coherence is the whole
    contract of `codd verify` here" (e.g. doc-only repositories, or pipelines
    whose test suite runs in a separate CI stage). Default: not allowed —
    a verification that executed nothing warns (plain verify) or fails the
    stage (greenfield autopilot).
    """
    return _verify_setting(dict(settings or {}), "allow_structural_only", False) is True


def _verify_setting(settings: dict[str, Any], key: str, default: Any) -> Any:
    verify = settings.get("verify")
    if not isinstance(verify, Mapping):
        return default
    value = verify.get(key, default)
    return default if value is None else value


def _scan_source_dirs(settings: dict[str, Any]) -> list[str]:
    scan = settings.get("scan")
    raw = scan.get("source_dirs") if isinstance(scan, Mapping) else None
    if isinstance(raw, list):
        dirs = [str(item) for item in raw if str(item).strip()]
        if dirs:
            return dirs
    return ["src/"]


def _test_timeout_seconds(settings: dict[str, Any]) -> float:
    return _positive_seconds(_verify_setting(settings, "test_timeout_seconds", None)) or DEFAULT_TEST_TIMEOUT_SECONDS


#: Dependency install can pull a large tree on a cold cache; give it a generous
#: but bounded budget (override via ``verify.install_timeout_seconds``).
DEFAULT_INSTALL_TIMEOUT_SECONDS = 900.0


def _install_timeout_seconds(settings: dict[str, Any]) -> float:
    return (
        _positive_seconds(_verify_setting(settings, "install_timeout_seconds", None))
        or DEFAULT_INSTALL_TIMEOUT_SECONDS
    )


def _resolve_typecheck_command(settings: dict[str, Any]) -> str | None:
    explicit = _verify_setting(settings, "typecheck_command", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    typecheck = settings.get("typecheck")
    if isinstance(typecheck, Mapping) and typecheck.get("enabled"):
        command = typecheck.get("command")
        if isinstance(command, str) and command.strip():
            return command.strip()
    return None


def _profile_needs_dependency_install(profile: "LanguageProfile") -> bool:
    """PROFILE-DRIVEN "this verify stage needs a node-style dependency install".

    The language-free signal that replaces the old typescript/node language-name
    comparison (Contract Kernel Cut Condition A): True iff the profile's ``typecheck`` command
    declares ``requires_materialized_deps`` AND the profile declares a
    ``toolchain.package_manager.materialize_command``. This mirrors the oracle's
    install-preflight predicate (v2.81 ``_oracle_requires_materialized_deps`` +
    ``_materialize_command``) scoped to the verify stage's static checker:

    * TypeScript — ``typecheck`` (tsc) sets ``requires_materialized_deps: true`` and
      the profile declares ``npm ci`` → True (tsc needs ``node_modules``).
    * Go — ``typecheck`` (``go test -run ^$``) opts OUT
      (``requires_materialized_deps: false``) → False (preserves "Go skips the
      preflight + default typecheck"), even though Go DOES declare a materialize
      command (``go mod download``) for its build/verify.
    * Python — declares no ``typecheck`` command → False.

    A profile with no ``typecheck`` command, no ``requires_materialized_deps`` on it,
    or no ``materialize_command`` is not a node-style verify stack here (False).
    """
    commands = getattr(profile, "commands", {}) or {}
    typecheck = commands.get("typecheck")
    if typecheck is None or not bool(getattr(typecheck, "requires_materialized_deps", False)):
        return False
    return _profile_materialize_command_argv(profile) is not None


def _profile_typecheck_command(profile: "LanguageProfile") -> str | None:
    """The profile's ``typecheck`` command as a shell string, or ``None``.

    Reads ``profile.commands['typecheck'].argv`` and joins it (TS → ``npx --no-install
    tsc --noEmit``) so the default typecheck is resolved FROM THE PROFILE, never a
    hardcoded ``tsc`` literal here. ``None`` when the profile declares no typecheck
    command / no argv (the caller then keeps its established default for an undeclared
    node project).
    """
    commands = getattr(profile, "commands", {}) or {}
    typecheck = commands.get("typecheck")
    argv = list(getattr(typecheck, "argv", ()) or ()) if typecheck is not None else []
    if not argv:
        return None
    return " ".join(str(part) for part in argv)


def _profile_materialize_command_argv(profile: "LanguageProfile") -> list[str] | None:
    """The profile's ``toolchain.package_manager.materialize_command`` argv, or ``None``.

    The language-free "this stack has a dependency installer" signal — mirrors the
    oracle's :func:`codd.implement_oracle._materialize_command` (argv portion only;
    verify_runner's install command itself stays :func:`node_install_command`, which is
    smarter about the package manager + lockfile, and is the seam the existing tests
    mock).
    """
    toolchain = getattr(profile, "toolchain", None)
    if toolchain is None:
        return None
    pm = getattr(toolchain, "package_manager", None) or {}
    raw = pm.get("materialize_command") if hasattr(pm, "get") else None
    if not raw or not hasattr(raw, "get"):
        return None
    argv = list(raw.get("argv") or [])
    return [str(part) for part in argv] if argv else None


try:  # tomllib is stdlib from Python 3.11; tomli is its 3.10 backport.
    import tomllib as _toml_parser  # type: ignore[import-not-found]
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as _toml_parser  # type: ignore[import-not-found, no-redef]
    except ModuleNotFoundError:
        _toml_parser = None  # type: ignore[assignment]


def _parse_error(path: Path) -> str | None:
    """Stdlib parse check for one file; None = parses (or unreadable/unknown)."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None  # binary/unreadable files are not this gate's business
    suffix = path.suffix.lower()
    try:
        if suffix == ".py":
            ast.parse(content)
        elif suffix == ".json":
            json.loads(content)
        elif suffix in {".yaml", ".yml"}:
            yaml.safe_load(content)
        elif suffix == ".toml" and _toml_parser is not None:
            _toml_parser.loads(content)
    except Exception as exc:  # noqa: BLE001 - any parse failure is the finding.
        return f"not valid {suffix.lstrip('.').upper()}: {exc}"
    return None


#: Command markers for the JS test runners whose 0-collected runs exit 0.
_JS_TEST_RUNNERS: tuple[str, ...] = ("vitest", "jest", "playwright")
#: Output signatures proving a JS runner collected/ran NOTHING.
_JS_NO_TESTS_MARKERS: tuple[str, ...] = (
    "no test files found",
    "no tests found",
    "no test suites found",
    "no tests ran",  # jest: "No tests found, exiting with code 0" / "no tests ran"
)

#: Positive "ran something" summaries (vitest ``Tests N passed``, jest
#: ``Tests: N passed``, playwright ``N passed``). If a JS runner shows none of
#: these AND no failure markers, it is treated as 0-collected.
_JS_TESTS_RAN_RE = re.compile(
    r"(tests?[:\s]+\d+\s+(?:passed|failed|skipped))|(\b\d+\s+(?:passed|failed)\b)",
    re.IGNORECASE,
)


def _js_test_runner_collected_zero(command: str, output: str) -> bool:
    """True when a JS test-runner command provably collected/ran 0 tests.

    Conservative and command-gated: only applies to vitest/jest/playwright
    commands (so pytest/cargo/go keep their own semantics). An explicit
    "no test files/tests/suites" marker is a definite zero; otherwise, the
    absence of BOTH a positive ``N passed/failed`` summary and any explicit
    failure marker is also treated as zero (these runners always print a count
    summary when they ran anything).
    """
    lowered_cmd = command.lower()
    if not any(runner in lowered_cmd for runner in _JS_TEST_RUNNERS):
        return False
    lowered = output.lower()
    if any(marker in lowered for marker in _JS_NO_TESTS_MARKERS):
        return True
    if _JS_TESTS_RAN_RE.search(output):
        return False
    # No positive count and no explicit "no tests" marker. Only call it zero
    # when the output is also free of an obvious failure/error signal, so a
    # crashed/garbled run is still reported as a normal failure by exit code.
    if "fail" in lowered or "error" in lowered:
        return False
    return True


def _command_output_tail(
    stdout: str | None,
    stderr: str | None,
    *,
    head_limit: int = 2000,
    tail_limit: int = 10000,
) -> str:
    """Repair-facing command-output window: keep the HEAD (first ``head_limit``
    chars) AND the TAIL (last ``tail_limit`` chars) (F5).

    A tail-only window dropped almost all evidence when many tests failed (11+
    failing tests overflow a 4000-char tail): the FIRST failing assertion and the
    call shape — the localization signal a repair needs — live at the head, while
    the run summary lives at the tail. Keeping both bounds the size while
    preserving both ends. Byte-for-byte identical to the old behaviour whenever
    the combined output already fits inside the window.
    """
    combined = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
    if len(combined) <= head_limit + tail_limit:
        return combined
    return f"{combined[:head_limit]}\n... (truncated) ...\n{combined[-tail_limit:]}"


_EVIDENCE_VARIABLE = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|"
    r"\b(?:0x[0-9a-f]+|[0-9a-f]{8,})\b|\d+", re.IGNORECASE,
)


def _group_evidence_lines(output: str) -> str:
    lines = output.splitlines()
    shapes = [_EVIDENCE_VARIABLE.sub("#", line) if line.strip() else None for line in lines]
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


def _failure_evidence_excerpt(project_root: Path, state_dir: Path, output: str) -> str:
    saved = record_full_failure(project_root, state_dir, output)
    excerpt = _command_output_tail(_group_evidence_lines(output), None)
    if excerpt == output.strip():
        return excerpt
    if saved is None:
        return f"{excerpt}\n[Full failure evidence could not be saved]"
    path, size = saved
    return f"{excerpt}\n[Full failure evidence: {path.as_posix()} ({size} bytes)]"


def _captured_test_output(stdout: str | None, stderr: str | None) -> str:
    return "\n".join(strip_ansi(part) for part in (stdout, stderr) if part)


def _last_line(text: str | None) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _any_runtime_executed(runtime_results: list[Any]) -> bool:
    """A runtime entry counts as executed unless it was skipped."""
    for entry in runtime_results or []:
        skipped = entry.get("skipped") if isinstance(entry, Mapping) else getattr(entry, "skipped", None)
        if not skipped:
            return True
    return False


def _execute_accepts_env(execute_callable: Any) -> bool:
    """True iff a template's ``execute`` accepts an ``env`` keyword.

    Every in-tree template does (its signature carries ``env``). A third-party /
    out-of-tree template registered on the older two-argument signature does NOT —
    it is then called without ``env`` so its spawn stays byte-identical to today.
    ``**kwargs`` counts as accepting ``env``.
    """
    try:
        params = inspect.signature(execute_callable).parameters
    except (TypeError, ValueError):
        return False
    if "env" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _template_execute(template: Any, command: str, *, cwd: Path, env: Mapping[str, str] | None) -> Any:
    """Call ``template.execute`` threading the harness spawn ``env`` when present.

    ``env is None`` (no provisioning state → brownfield / other language / manual)
    OR an old-signature out-of-tree template ⇒ the legacy two-argument call ⇒ the
    spawn environment is byte-identical to before this seam existed. The runner —
    not the template — owns reading the state artifact; this shim only forwards.
    """
    if env is not None and _execute_accepts_env(template.execute):
        return template.execute(command, cwd=cwd, env=env)
    return template.execute(command, cwd=cwd)


def _new_template(
    template_cls: type[Any],
    template_config: dict[str, Any],
    *,
    per_node_seconds: float | None = None,
) -> Any:
    effective_config = _template_config_with_timeout_cap(template_config, per_node_seconds)
    if effective_config:
        try:
            return template_cls(config=effective_config)
        except TypeError:
            pass
        if per_node_seconds is not None:
            try:
                return template_cls(**effective_config)
            except TypeError:
                pass
            if "timeout" in effective_config:
                try:
                    return template_cls(timeout=effective_config["timeout"])
                except TypeError:
                    pass
    return template_cls()


def _runtime_state(node: Any, project_root: Path, template_config: dict[str, Any]) -> _RuntimeVerificationState:
    attributes = dict(getattr(node, "attributes", {}) or {})
    expected = attributes.get("expected_outcome") if isinstance(attributes.get("expected_outcome"), dict) else {}
    journey = expected.get("journey") if isinstance(expected.get("journey"), dict) else None
    steps = _journey_steps(journey)
    target = attributes.get("target") or expected.get("target") or _journey_target(journey)
    return _RuntimeVerificationState(
        identifier=str(attributes.get("identifier") or getattr(node, "id", "")),
        target=str(target or ""),
        project_root=project_root,
        source=_optional_string(attributes.get("source") or expected.get("source")),
        actual_check_command=_optional_string(attributes.get("actual_check_command") or expected.get("actual_check_command")),
        journey=journey,
        steps=steps,
        cdp_browser_config=template_config,
    )


def _journey_steps(journey: dict[str, Any] | None) -> list[Any]:
    if not isinstance(journey, dict):
        return []
    cdp_steps = journey.get("cdp_steps")
    if isinstance(cdp_steps, list):
        return cdp_steps
    steps = journey.get("steps")
    return steps if isinstance(steps, list) else []


def _journey_target(journey: dict[str, Any] | None) -> str:
    if not isinstance(journey, dict):
        return ""
    for step in _journey_steps(journey):
        if not isinstance(step, dict) or step.get("action") != "navigate":
            continue
        target = step.get("target") or step.get("url")
        if target:
            return str(target)
    return str(journey.get("target") or journey.get("url") or "")


def _verification_template_settings(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    verification = settings.get("verification")
    templates = verification.get("templates") if isinstance(verification, dict) else None
    if not isinstance(templates, dict):
        return {}
    return {str(key): dict(value) for key, value in templates.items() if isinstance(value, Mapping)}


def _verification_per_node_seconds(settings: dict[str, Any]) -> float | None:
    return _verification_timeout_seconds(settings, "per_node_seconds")


def _verification_total_seconds(settings: dict[str, Any]) -> float | None:
    return _verification_timeout_seconds(settings, "total_seconds")


def _verification_timeout_seconds(settings: dict[str, Any], key: str) -> float | None:
    """Resolve one ``verify.verification_timeout`` bound, env override winning.

    The committed value is a PERMANENT policy (a fast-fail CI budget, say),
    while "run every verification node this once, however long it takes" is a
    RUN-scoped intent. Without a run-scoped entry the only way to express the
    second is to edit the first — which mutates the project's committed
    contract (and anything hashed off it) to answer a one-off question.

    Resolution happens HERE, at the single choke point every caller of the
    runner shares, so the override reaches the embedded verifications too
    (``codd stack update-lock``'s ordinary verify, the repair loop, the
    greenfield autopilot) and not merely one CLI flag's call site.

    Unset/blank ⇒ the committed value, byte-identical to before. Present but
    not a positive number ⇒ an honest error naming the variable; a typo'd
    budget must never silently degrade into "no override".
    """
    override = _timeout_env_override(_VERIFICATION_TIMEOUT_ENV_VARS[key])
    if override is not None:
        return override
    verify = settings.get("verify")
    timeout_config = verify.get("verification_timeout") if isinstance(verify, dict) else None
    if not isinstance(timeout_config, Mapping):
        return None
    return _positive_seconds(timeout_config.get(key))


#: Run-scoped entry for each ``verify.verification_timeout`` bound. Mirrors the
#: ``CODD_CDP_BASE_URL`` precedent: an environment variable, because a run-scoped
#: override must reach every entry point that runs a verification — including the
#: ones with no command line of their own — and must not require touching the
#: project's committed configuration.
_VERIFICATION_TIMEOUT_ENV_VARS: dict[str, str] = {
    "per_node_seconds": "CODD_VERIFICATION_TIMEOUT_PER_NODE_SECONDS",
    "total_seconds": "CODD_VERIFICATION_TIMEOUT_TOTAL_SECONDS",
}


def _timeout_env_override(env_name: str) -> float | None:
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return None
    seconds = _positive_seconds(raw.strip())
    if seconds is None:
        raise ValueError(
            f"{env_name} must be a positive number of seconds (got {raw.strip()!r})"
        )
    return seconds


def _template_config_with_timeout_cap(template_config: dict[str, Any], per_node_seconds: float | None) -> dict[str, Any]:
    config = dict(template_config)
    if per_node_seconds is None:
        return config

    timeout = _positive_seconds(config.get("timeout"), milliseconds_allowed=True)
    config["timeout"] = min(timeout, per_node_seconds) if timeout is not None else per_node_seconds

    timeout_seconds = _positive_seconds(config.get("timeout_seconds"))
    config["timeout_seconds"] = min(timeout_seconds, per_node_seconds) if timeout_seconds is not None else per_node_seconds

    step_timeout_seconds = _positive_seconds(config.get("step_timeout_seconds"))
    config["step_timeout_seconds"] = (
        min(step_timeout_seconds, per_node_seconds) if step_timeout_seconds is not None else per_node_seconds
    )
    return config


def _positive_seconds(value: Any, *, milliseconds_allowed: bool = False) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    if milliseconds_allowed and seconds > 1000:
        seconds = seconds / 1000
    return seconds


def _runtime_result(node_id: str, template_ref: str, passed: bool, output: str) -> dict[str, Any]:
    return {
        "check_name": "verification_test_runtime",
        "node_id": node_id,
        "template_ref": template_ref,
        "passed": passed,
        "skipped": False,
        "output": output,
        "duration": 0.0,
    }


#: Verification templates whose runner needs a node/npm toolchain (a
#: ``package.json`` + installed ``node_modules``). The toolchain-coherence
#: preflight uses this to turn a cryptic runtime ``Cannot find module`` into an
#: explicit, attributable CoDD contract failure.
_NODE_VERIFICATION_TEMPLATES = frozenset({"playwright", "vitest"})


def _runtime_toolchain_failure(template_ref: str, project_root: Path) -> str | None:
    """Preflight: a node test harness needs a node manifest to be runnable.

    When a generated verification node names a node/Playwright harness but the
    project has no ``package.json``, the runner would execute ``npx playwright``
    (or ``vitest``) and fail with a cryptic ``Cannot find module
    '@playwright/test'`` at runtime — a failure that looks like, but is not, a
    source-code defect. Convert it into an explicit CoDD contract failure BEFORE
    running, so it is attributable.

    This is anti-cryptic-failure, NOT anti-false-green: the run was already
    honest-failing. The gate only ever rewrites the *message* of an existing
    red; it never turns a red green, and it never fires when the toolchain IS
    present (``package.json`` exists) so node/TS projects are unaffected.
    """
    if template_ref in _NODE_VERIFICATION_TEMPLATES:
        if not (project_root / "package.json").is_file():
            return (
                "verification template requires a node test harness "
                f"('{template_ref}') but no package.json exists at the project root. "
                "Either select a language-native E2E harness for this project, or "
                "provision a harness-owned node manifest declaring the test toolchain "
                "(e.g. @playwright/test)."
            )
    return None


def _skipped_result(node_id: str, reason: str) -> dict[str, Any]:
    if reason == "verification-test":
        output = "Skipped: verification-test by user request"
    else:
        output = f"Skipped: {reason}"
    return {
        "check_name": "verification_test_runtime",
        "node_id": node_id,
        "template_ref": "",
        "passed": None,
        "skipped": True,
        "skip_reason": reason,
        "output": output,
        "duration": 0.0,
    }


def _runtime_output(node_id: str, passed: bool, output: Any) -> str:
    text = str(output or "")
    if passed:
        return text
    return text or _failure_output(node_id, "verification test failed")


def _failure_output(node_id: str, message: str) -> str:
    return f"[FAIL] verification_test: {node_id}: {message}"


def _timeout_output(node_id: str, exc: subprocess.TimeoutExpired) -> str:
    timeout = getattr(exc, "timeout", None)
    if timeout is None:
        return f"[TIMEOUT] verification_test: {node_id} exceeded timeout"
    return f"[TIMEOUT] verification_test: {node_id} exceeded {timeout:g}s"


def _result_passed(result: Any) -> bool:
    # Converged onto the single shared predicate (codd.dag.result_status) so the
    # repair path cannot drift back to the ``is not False`` false-green: a
    # verdict-less / malformed red result is now correctly treated as NOT passed
    # and surfaced as a repairable failure.
    return _shared_result_passed(result)


def _result_severity(result: Any) -> str:
    return str(_result_value(result, "severity") or "red")


def _result_value(result: Any, key: str) -> Any:
    if isinstance(result, dict):
        return result.get(key)
    return getattr(result, key, None)


def _result_message(details: dict[str, Any]) -> str:
    message = details.get("message")
    if message:
        return str(message)
    for key in ("violations", "missing_impl_files", "orphan_edges", "dangling_refs", "incomplete_tasks"):
        value = details.get(key)
        if value:
            return f"{key}: {value}"
    return "verification check failed"


def _plain_data(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Mapping):
        return {str(key): _plain_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain_data(item) for item in value]
    if isinstance(value, tuple):
        return [_plain_data(item) for item in value]
    if hasattr(value, "__dict__"):
        return {str(key): _plain_data(item) for key, item in vars(value).items()}
    return value


def _failed_nodes(failures: list[VerificationFailure]) -> list[str]:
    nodes: list[str] = []
    for failure in failures:
        _collect_node_refs(failure.details, nodes)
    return _dedupe(nodes)


def _evidence_nodes(failures: list[VerificationFailure]) -> list[str]:
    """Read-only evidence paths (failing test files) rolled up from B0 attribution
    for the aggregate report (F3). NEVER edit targets; kept separate from
    ``failed_nodes`` so the repair engine can localize from them without being
    handed a test to neuter."""
    nodes: list[str] = []
    for failure in failures:
        details = getattr(failure, "details", None)
        if isinstance(details, Mapping):
            evidence = details.get("evidence_nodes")
            if isinstance(evidence, list):
                nodes.extend(str(entry) for entry in evidence if isinstance(entry, str) and entry)
    return _dedupe(nodes)


def _aggregate_attribution(failures: list[VerificationFailure]) -> tuple[str, bool]:
    """Roll B0 per-failure attribution up to the aggregate report.

    ``code_addressable`` is True if ANY constituent failure is a code-addressable
    test/typecheck failure — that is enough to justify the repairability
    "observed ⇒ current" bypass for the batch. ``failure_class`` reports the
    first code-addressable class found (falling back to the first class present)
    purely for diagnostics.
    """
    classes = [str(f.details.get("failure_class") or "") for f in failures if f.details.get("failure_class")]
    code_addressable = any(bool(f.details.get("code_addressable")) for f in failures)
    failure_class = ""
    for failure in failures:
        if failure.details.get("code_addressable"):
            failure_class = str(failure.details.get("failure_class") or "")
            break
    if not failure_class and classes:
        failure_class = classes[0]
    return failure_class, code_addressable


def _collect_node_refs(value: Any, nodes: list[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in {"node", "node_id", "from_id", "to_id", "from_node", "to_node", "design_doc", "node_id"}:
                if isinstance(item, str) and item:
                    nodes.append(item)
            elif key in {"missing_impl_files", "dangling_refs", "unreachable_nodes", "failed_nodes"}:
                if isinstance(item, list):
                    nodes.extend(str(entry) for entry in item if isinstance(entry, str) and entry)
            else:
                _collect_node_refs(item, nodes)
        return
    if isinstance(value, list):
        for item in value:
            _collect_node_refs(item, nodes)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        deduped.append(value)
    return deduped


def _dag_snapshot(dag: DAG | None) -> dict[str, Any]:
    if dag is None:
        return {"nodes": [], "edges": []}
    return {
        "node_count": len(dag.nodes),
        "edge_count": len(dag.edges),
        "nodes": sorted(dag.nodes)[:50],
        "edges": [
            {"from_id": edge.from_id, "to_id": edge.to_id, "kind": edge.kind}
            for edge in sorted(dag.edges, key=lambda item: (item.from_id, item.to_id, item.kind))[:50]
        ],
    }


def _optional_string(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def _is_missing_expected_proof_break(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "expected proof break" in message and ("does not contain" in message or "missing" in message)


__all__ = [
    "DEFAULT_CHECKS",
    "SOURCE_INTEGRITY_EXTENSIONS",
    "SOURCE_INTEGRITY_MAX_FILES",
    "STRUCTURAL_ONLY_WARNING",
    "VerificationFailure",
    "VerificationResult",
    "VerifyRunner",
    "run_standalone_verify",
    "structural_only_allowed",
]
