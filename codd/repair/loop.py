"""Repair loop orchestration."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
from stat import S_ISREG
import subprocess
from typing import Any, Callable, Iterator, Literal, Mapping

from codd.config import find_codd_dir, load_project_config
from codd.dag import DAG
from codd.dag.impact import is_test_path
from codd.path_safety import project_relative_path, resolve_project_path
from codd.repair.approval_repair import (
    RepairApprovalError,
    RepairApprovalMode,
    approve_repair_proposal,
)
from codd.repair.auto_scope_guard import (
    evaluate_auto_patch_scope,
    _is_oracle_artifact,
    _is_stack_contract_artifact,
    _is_test_file,
    _normalize,
    _scope_path_checker,
)
from codd.repair.design_context import classify_terminal_reason, design_closure_node_ids
from codd.repair.engine import get_repair_engine
from codd.repair.history import (
    HistoryUnavailableError, RepairHistory, applied_diff, capture_candidate,
    render_repair_context, verification_remaining,
)
from codd.repair.repair_result import RepairResult
from codd.repair.schema import (
    ApplyResult,
    RepairProposal,
    RootCauseAnalysis,
    VerificationFailureReport,
)


RepairLoopStatus = Literal[
    "REPAIR_SUCCESS",
    "PARTIAL_SUCCESS",
    "MAX_ATTEMPTS_REACHED",
    "REPAIR_EXHAUSTED",
    "REPAIR_REJECTED_BY_HITL",
    "REPAIR_FAILED",
]


@dataclass
class RepairLoopConfig:
    max_attempts: int = 10
    approval_mode: RepairApprovalMode = "required"
    history_dir: Path = field(default_factory=lambda: Path(".codd/repair_history"))
    engine_name: str = "llm"
    notify_callable: Callable[[str], None] | None = None
    llm_client: Any | None = None
    repo_path: Path | str | None = None
    #: Resolved (in-memory) project config to consult for the approval gate.
    #: When set, the loop uses THIS for the whole run instead of re-reading
    #: codd.yaml from disk — so a per-run opt-in (``apply_repair_mode`` for
    #: ``--repair-mode automatic`` / the greenfield autopilot) actually reaches
    #: :func:`approve_repair_proposal`. Read-only: typed as ``Mapping`` and never
    #: mutated, so a repair cannot grant itself more approval by editing
    #: codd.yaml mid-loop. ``None`` keeps the legacy disk re-read (plain
    #: brownfield ``codd verify --auto-repair`` stays owner-gated on disk config).
    codd_yaml: Mapping[str, Any] | None = None


@dataclass
class RepairAttemptRecord:
    attempt_n: int
    failure_report: VerificationFailureReport
    rca: RootCauseAnalysis | None
    proposal: RepairProposal | None
    apply_result: ApplyResult
    post_verify_passed: bool | None
    evidence: dict | None = None


@dataclass
class RepairabilityClassification:
    repairable: list[VerificationFailureReport] = field(default_factory=list)
    pre_existing: list[VerificationFailureReport] = field(default_factory=list)
    unrepairable: list[VerificationFailureReport] = field(default_factory=list)


class NullRepairabilityClassifier:
    def classify(
        self,
        violations: list[VerificationFailureReport],
        *,
        baseline_ref: str | None = None,
    ) -> RepairabilityClassification:
        return RepairabilityClassification(repairable=list(violations))


class FirstViolationPicker:
    def pick(self, violations: list[VerificationFailureReport], *, dag: DAG | None = None) -> VerificationFailureReport:
        if not violations:
            raise ValueError("at least one repairable violation is required")
        return violations[0]


@dataclass
class RepairLoopOutcome:
    status: RepairLoopStatus
    attempts: list[RepairAttemptRecord]
    history_session_dir: Path
    error_message: str | None = None
    pre_existing_violations: list[VerificationFailureReport] = field(default_factory=list)
    unrepairable_violations: list[VerificationFailureReport] = field(default_factory=list)
    remaining_violations: list[VerificationFailureReport] = field(default_factory=list)
    partial_success_patches: list[str] = field(default_factory=list)
    baseline_ref: str | None = None
    reason: str = ""
    #: F7 (T1) — the failing test files a scope-guard rejection blocked, when EVERY
    #: offending patch path fell under the test-file rule AND the primary failure is
    #: ``verify_contract_not_green``. Threaded so the greenfield pipeline can route a
    #: DEFECTIVE test transcription to the phase that HAS test-write authority
    #: (implement's test authorship) instead of dead-ending at REPAIR_FAILED. Empty
    #: for a MIXED proposal (test + oracle/gate-control offenders stay hard terminals).
    blocked_test_paths: list[str] = field(default_factory=list)
    #: F7 (T2) — a claim-only proposal's ``test_defect_claim`` entries, carried on the
    #: structured terminal so the pipeline can re-derive the named test(s). The claim
    #: is checked by re-derivation + fresh verify, NEVER trusted.
    test_defect_claim: list[dict] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.status in {"REPAIR_SUCCESS", "PARTIAL_SUCCESS"}

    def to_repair_result(self) -> RepairResult:
        status = {
            "REPAIR_SUCCESS": "SUCCESS",
            "PARTIAL_SUCCESS": "PARTIAL_SUCCESS",
            "MAX_ATTEMPTS_REACHED": "MAX_ATTEMPTS_REACHED",
        }.get(self.status, "REPAIR_FAILED")
        return RepairResult(
            success=self.success,
            status=status,  # type: ignore[arg-type]
            attempts=len(self.attempts),
            applied_patches=list(self.partial_success_patches),
            pre_existing_violations=list(self.pre_existing_violations),
            unrepairable_violations=list(self.unrepairable_violations),
            remaining_violations=list(self.remaining_violations),
            partial_success_patches=list(self.partial_success_patches),
            reason=self.reason or self.status,
        )


class RepairLoop:
    def __init__(
        self,
        config: RepairLoopConfig,
        project_root: Path,
        *,
        repairability_classifier: Any | None = None,
        primary_picker: Any | None = None,
    ):
        self.config = config
        self.project_root = Path(project_root)
        self.history = RepairHistory()
        self.repairability_classifier = repairability_classifier or _default_repairability_classifier(config)
        self.primary_picker = primary_picker or _default_primary_picker()

    def run(
        self,
        failure: VerificationFailureReport,
        dag: DAG,
        *,
        verify_callable: Callable[[], Any],
        max_attempts: int | None = None,
        baseline_ref: str | None = None,
        initial_verify_result: Any | None = None,
    ) -> RepairLoopOutcome:
        """Run repair attempts until verification passes or policy stops the loop."""

        session_dir = self.history.new_session(self._history_dir())
        attempts: list[RepairAttemptRecord] = []
        # Resolve the approval config ONCE for the whole loop. A per-run opt-in
        # (apply_repair_mode for --repair-mode automatic / greenfield autopilot)
        # arrives via self.config.codd_yaml; absent that, fall back to disk. Using
        # the SAME resolved config for every attempt means a repair cannot grant
        # itself more approval rights by editing codd.yaml mid-loop.
        codd_yaml = (
            self.config.codd_yaml
            if self.config.codd_yaml is not None
            else self._load_codd_yaml()
        )
        resolved_baseline_ref = baseline_ref or self._capture_current_head()
        current_violations = _violations_from_verify_result(initial_verify_result, fallback=failure)
        applied_patch_files: list[str] = []
        pre_existing: list[VerificationFailureReport] = []
        unrepairable: list[VerificationFailureReport] = []
        # F2: per-violation-key strike counter. An engine failure (bad analyze /
        # propose JSON, a no-patch proposal, a rejected diff, an apply exception)
        # is a STRIKE that consumes the attempt and RETAINS the violation; only
        # ``engine_failure_strikes`` CONSECUTIVE strikes on the SAME key rule it
        # unrepairable. "Is this observed failure repairable?" is open-world — it
        # gets STEERED (retried within budget), never JUDGED terminal on one strike.
        # The counter is keyed by the failure's STABLE identity (_strike_key), not
        # by its full message: the same failing test prints different text on every
        # run, and a re-verify would otherwise restart its strikes from zero.
        strikes: dict[tuple[str, tuple[str, ...], tuple[str, ...]], int] = {}
        engine_failure_strikes = _engine_failure_strikes(codd_yaml)

        try:
            engine = self._new_engine()
        except (KeyError, TypeError, ValueError) as exc:
            return self._finalize(
                session_dir,
                "REPAIR_FAILED",
                attempts,
                str(exc),
                baseline_ref=resolved_baseline_ref,
                reason=str(exc),
            )

        current_failure = failure
        self._evidence_paths = self._declared_evidence_paths(failure, dag, codd_yaml)
        self._evidence_config = dict(codd_yaml or {})
        original = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
        initial_plain = _to_plain_data(initial_verify_result)
        previous_observations = initial_plain.get("observations", []) if isinstance(initial_plain, dict) else []
        effective_max_attempts = _positive_attempts(max_attempts if max_attempts is not None else self.config.max_attempts)
        for attempt_n in range(effective_max_attempts):
            classification = self._classify_violations(current_violations, resolved_baseline_ref)
            pre_existing = _merge_violations(pre_existing, classification.pre_existing)
            unrepairable = _merge_violations(unrepairable, classification.unrepairable)
            # A failure already ruled unrepairable by strikes stays ruled out when a
            # re-verify reports it again; it does not consume further attempts.
            repairable = _open_violations(classification.repairable, strikes, engine_failure_strikes)
            for violation in classification.repairable:
                if violation not in repairable and all(
                    _strike_key(known) != _strike_key(violation) for known in unrepairable
                ):
                    unrepairable = _merge_violations(unrepairable, [violation])
            if not repairable:
                status = _classified_work_status(applied_patch_files, pre_existing, unrepairable)
                return self._finalize(
                    session_dir,
                    status,
                    attempts,
                    None,
                    pre_existing_violations=pre_existing,
                    unrepairable_violations=unrepairable,
                    remaining_violations=pre_existing + unrepairable,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    reason=self._terminal_reason(pre_existing + unrepairable, dag),
                )

            current_failure = self._pick_primary_violation(repairable, dag)
            failure_key = _strike_key(current_failure)
            self._evidence_paths.update(self._declared_evidence_paths(current_failure, dag, codd_yaml))
            candidate = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
            evidence = self._active_evidence = {
                "stage": "analyze", "status": "unfinished", "original_context": original,
                "candidate_before": candidate, "calls": [], "missing": [],
                "known_failures": _to_plain_data(current_violations),
                "verification": {"invoked": False, "observations": [], "remaining": []},
                "previous_observations": previous_observations,
            }
            self.history.begin_attempt(session_dir, attempt_n, current_failure, evidence)
            repair_context = render_repair_context(attempts, candidate, effective_max_attempts - attempt_n,
                                                   failure=current_failure)

            def record_call(event: str, **data: Any) -> None:
                self.history.record_call(session_dir, attempt_n, evidence, event, **data)

            rca = None
            proposal = None
            try:
                analyze = engine.analyze
                analysis_kwargs = _supported_kwargs(
                    analyze, explicit_only=("auto_scope",), repair_context=repair_context, record_call=record_call,
                    **({"auto_scope": True} if self.config.approval_mode == "auto" else {}),
                )
                rca = analyze(current_failure, dag, **analysis_kwargs)
                file_contents = None
                if "auto_scope" in analysis_kwargs and "repair_context" in analysis_kwargs:
                    rca, file_contents = self._retry_out_of_scope_analysis(
                        analyze, rca, current_failure, dag, codd_yaml, analysis_kwargs, evidence,
                    )
                evidence["stage"] = "propose"
                self.history.update_evidence(session_dir, attempt_n, evidence)
                if file_contents is None:
                    file_contents = self._load_affected_file_contents(rca, dag)
                proposal = self._propose_fix(engine, rca, file_contents, current_failure,
                                             repair_context=repair_context, record_call=record_call)
            except HistoryUnavailableError:
                # A logging precondition failure is NOT an engine strike/replay.
                raise
            except Exception as exc:  # noqa: BLE001 - repair engines are plug-ins.
                evidence.update(status="failed", error=f"{type(exc).__name__}: {exc}")
                attempts.append(self._record_attempt(session_dir, attempt_n, current_failure, rca, proposal,
                                                     ApplyResult(False, [], [], "apply not executed"), None))
                # F2: engine failure is a STRIKE, not a verdict. Consume the
                # attempt, RETAIN the violation (do not remove it from the set),
                # and only after N consecutive strikes on this key rule it
                # unrepairable. Budget (max_attempts) still bounds everything.
                strikes[failure_key] = strikes.get(failure_key, 0) + 1
                if strikes[failure_key] < engine_failure_strikes:
                    continue
                unrepairable = _merge_violations(unrepairable, [current_failure])
                current_violations = _without_violation(classification.repairable, current_failure)
                if not _open_violations(current_violations, strikes, engine_failure_strikes):
                    status = _classified_work_status(applied_patch_files, pre_existing, unrepairable)
                    return self._finalize(
                        session_dir,
                        status,
                        attempts,
                        str(exc),
                        pre_existing_violations=pre_existing,
                        unrepairable_violations=unrepairable,
                        remaining_violations=pre_existing + unrepairable,
                        partial_success_patches=applied_patch_files,
                        baseline_ref=resolved_baseline_ref,
                        reason=self._terminal_reason(pre_existing + unrepairable, dag),
                    )
                continue

            # F7 (T2): a CLAIM-ONLY proposal (a legal ``test_defect_claim`` and no
            # patches) is a STRUCTURED terminal, NOT an F2 strike-exception — the
            # engine reported a test transcription no design-conforming impl can
            # satisfy instead of attempting the forbidden test edit. Finalize
            # REPAIR_FAILED but thread the claim + its files so the greenfield
            # pipeline can re-derive the named test(s). The claim is NEVER trusted
            # here; it is checked downstream by re-derivation + fresh verify.
            claim = list(getattr(proposal, "test_defect_claim", None) or [])
            evidence["stage"] = "approval"
            if claim and not proposal.patches:
                apply_result = ApplyResult(False, [], [], "test_defect_claim (no patch proposed)")
                attempts.append(
                    self._record_attempt(
                        session_dir, attempt_n, current_failure, rca, proposal, apply_result, None
                    )
                )
                return self._finalize(
                    session_dir,
                    "REPAIR_FAILED",
                    attempts,
                    None,
                    remaining_violations=current_violations,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    reason="TEST_DEFECT_CLAIM",
                    blocked_test_paths=_claim_files(claim),
                    test_defect_claim=claim,
                )

            try:
                approved = approve_repair_proposal(
                    proposal,
                    approval_mode=self.config.approval_mode,
                    codd_yaml=codd_yaml,
                    notify_callable=self.config.notify_callable,
                )
            except RepairApprovalError as exc:
                apply_result = ApplyResult(False, [], _proposal_files(proposal), str(exc))
                attempts.append(
                    self._record_attempt(
                        session_dir,
                        attempt_n,
                        current_failure,
                        rca,
                        proposal,
                        apply_result,
                        None,
                    )
                )
                return self._finalize(
                    session_dir,
                    "REPAIR_FAILED",
                    attempts,
                    str(exc),
                    remaining_violations=current_violations,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    reason=str(exc),
                )

            if not approved:
                apply_result = ApplyResult(False, [], _proposal_files(proposal), "repair proposal rejected")
                attempts.append(
                    self._record_attempt(
                        session_dir,
                        attempt_n,
                        current_failure,
                        rca,
                        proposal,
                        apply_result,
                        None,
                    )
                )
                return self._finalize(
                    session_dir,
                    "REPAIR_REJECTED_BY_HITL",
                    attempts,
                    None,
                    remaining_violations=current_violations,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    reason="REPAIR_REJECTED_BY_HITL",
                )

            # Code-level patch-scope guard (anti-false-green). In AUTO mode the
            # approval gate alone cannot stop a proposal from editing the ORACLE
            # (codd.yaml / pytest config / package.json test script / conftest /
            # CI workflow / a design-spec doc that derives a test) to satisfy
            # buggy code — a false-green the post-repair verify cannot catch
            # (it would re-check the weakened oracle). Enforce, per the picked
            # primary failure + RCA, that every patch path is in the editable
            # candidate set and role-appropriate. An out-of-scope edit is an
            # honest rejection (REPAIR_FAILED) in non-interactive auto mode.
            scope = self._auto_scope_decision(codd_yaml, proposal, current_failure, rca)
            evidence["stage"] = "scope"
            if scope is not None and not scope.allowed:
                apply_result = ApplyResult(False, [], _proposal_files(proposal), scope.reason)
                attempts.append(
                    self._record_attempt(
                        session_dir,
                        attempt_n,
                        current_failure,
                        rca,
                        proposal,
                        apply_result,
                        None,
                    )
                )
                # F7 (T1): the guard-event channel. When the rejection is a PURE
                # test-transcription block — every offending path fell under the
                # test-file rule AND the primary failure is verify_contract_not_green
                # — thread the blocked test paths onto the (still hard) REPAIR_FAILED
                # terminal so the greenfield pipeline can re-derive them from the
                # design. A MIXED proposal (a test path + an oracle/gate-control
                # offender) does NOT qualify; the scope guard is byte-unchanged and
                # still rejects the whole proposal.
                blocked = _blocked_test_paths_from_scope(scope, current_failure)
                return self._finalize(
                    session_dir,
                    "REPAIR_FAILED",
                    attempts,
                    scope.reason,
                    remaining_violations=current_violations,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    blocked_test_paths=blocked,
                    reason=scope.reason,
                )

            apply_exception = False
            # Only approved, scope-checked targets join the snapshot. A proposal
            # never grants read access to a secret or an out-of-project file.
            for path in self._candidate_paths(rca, dag):
                self._evidence_paths.setdefault(path, "target")
            evidence["candidate_before"] = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
            evidence["stage"] = "apply"
            self.history.update_evidence(session_dir, attempt_n, evidence)
            try:
                apply_result = engine.apply(proposal)
            except Exception as exc:  # noqa: BLE001 - repair engines are plug-ins.
                apply_exception = True
                apply_result = ApplyResult(False, [], _proposal_files(proposal), str(exc))

            verify_result = None
            post_verify_passed: bool | None = None
            evidence["candidate_after"] = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
            if apply_result.success:
                # A clean apply breaks the consecutive-strike chain for this key.
                strikes.pop(failure_key, None)
                applied_patch_files.extend(_applied_patch_files(apply_result, proposal))
                evidence["stage"] = "verify"
                evidence["verification"].update(invoked=True, started_at=datetime.now(timezone.utc).isoformat())
                self.history.update_evidence(session_dir, attempt_n, evidence)
                try:
                    verify_result = verify_callable()
                except Exception as exc:
                    evidence.update(status="failed", error=f"{type(exc).__name__}: {exc}")
                    evidence["verification"]["finished_at"] = datetime.now(timezone.utc).isoformat()
                    self._record_attempt(session_dir, attempt_n, current_failure, rca, proposal, apply_result, None)
                    raise  # preserve the existing verify-exception control flow
                finally:
                    evidence["verification"]["finished_at"] = datetime.now(timezone.utc).isoformat()
                post_verify_passed = _verification_passed(verify_result)
                plain_verify = _to_plain_data(verify_result)
                previous_observations = plain_verify.get("observations", []) if isinstance(plain_verify, dict) else []

            attempts.append(
                self._record_attempt(
                    session_dir,
                    attempt_n,
                    current_failure,
                    rca,
                    proposal,
                    apply_result,
                    verify_result,
                )
            )

            if not apply_result.success:
                if apply_exception:
                    # F2: an apply-time exception is a STRIKE, not a verdict —
                    # same steer-don't-judge rule as the propose path above. A
                    # non-exception apply failure (e.g. a rejected diff) already
                    # retains the violation via the plain ``continue`` below.
                    strikes[failure_key] = strikes.get(failure_key, 0) + 1
                    if strikes[failure_key] >= engine_failure_strikes:
                        unrepairable = _merge_violations(unrepairable, [current_failure])
                        current_violations = _without_violation(classification.repairable, current_failure)
                        if not _open_violations(current_violations, strikes, engine_failure_strikes):
                            status = _classified_work_status(applied_patch_files, pre_existing, unrepairable)
                            return self._finalize(
                                session_dir,
                                status,
                                attempts,
                                apply_result.error_message,
                                pre_existing_violations=pre_existing,
                                unrepairable_violations=unrepairable,
                                remaining_violations=pre_existing + unrepairable,
                                partial_success_patches=applied_patch_files,
                                baseline_ref=resolved_baseline_ref,
                                reason=self._terminal_reason(pre_existing + unrepairable, dag),
                            )
                continue
            if post_verify_passed:
                return self._finalize(
                    session_dir,
                    "REPAIR_SUCCESS",
                    attempts,
                    None,
                    pre_existing_violations=pre_existing,
                    unrepairable_violations=unrepairable,
                    partial_success_patches=applied_patch_files,
                    baseline_ref=resolved_baseline_ref,
                    reason="REPAIR_SUCCESS",
                )

            current_violations = _violations_from_verify_result(verify_result, fallback=current_failure)
            current_failure = current_violations[0]

        status = "PARTIAL_SUCCESS" if applied_patch_files else "MAX_ATTEMPTS_REACHED"
        return self._finalize(
            session_dir,
            status,
            attempts,
            None,
            pre_existing_violations=pre_existing,
            unrepairable_violations=unrepairable,
            remaining_violations=current_violations,
            partial_success_patches=applied_patch_files,
            baseline_ref=resolved_baseline_ref,
            reason="MAX_ATTEMPTS_REACHED",
        )

    def _new_engine(self) -> Any:
        engine_cls = get_repair_engine(self.config.engine_name)
        try:
            return engine_cls(project_root=self.project_root)
        except TypeError:
            return engine_cls()

    def _record_attempt(
        self,
        session_dir: Path,
        attempt_n: int,
        failure: VerificationFailureReport,
        rca: RootCauseAnalysis | None,
        proposal: RepairProposal | None,
        apply_result: ApplyResult,
        verify_result: Any,
    ) -> RepairAttemptRecord:
        post_verify_passed = _verification_passed(verify_result) if verify_result is not None else None
        evidence = getattr(self, "_active_evidence", None)
        if evidence is not None:
            if "candidate_after" not in evidence:
                evidence["candidate_after"] = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
            after = evidence["candidate_after"]
            current = capture_candidate(self.project_root, self._evidence_paths, self._evidence_config)
            evidence["candidate_current"] = current
            evidence["actual_diff"] = applied_diff(evidence["candidate_before"], after)
            plain_verify = _to_plain_data(verify_result)
            verification = evidence["verification"]
            verification.update(candidate_changed=after["id"] != current["id"], passed=post_verify_passed,
                                observations=plain_verify.get("observations", []) if isinstance(plain_verify, dict) else [],
                                result_availability="captured" if verify_result is not None else "not available")
            verification["remaining"] = verification_remaining(
                evidence["known_failures"], verify_result, invoked=verification["invoked"],
                changed=verification["candidate_changed"], previous_observations=evidence["previous_observations"])
            if evidence["status"] == "unfinished":
                evidence["status"] = "completed"
            evidence["raw"] = {"attempt_directory": str(session_dir / f"attempt_{attempt_n}"),
                               "post_verify": "post_repair_verify.yaml", "note": "private original; not automatically read by model"}
        try:
            self.history.record_attempt(
                session_dir,
                attempt_n,
                failure,
                rca,
                proposal,
                apply_result,
                _to_plain_data(verify_result) if verify_result is not None else None,
                evidence=evidence,
            )
        except OSError as exc:
            # Post-execution measurement failure must not re-consume generation.
            if evidence is None:
                raise
            evidence["missing"].append(f"attempt persistence failed: {type(exc).__name__}")
            self.history.update_evidence(session_dir, attempt_n, evidence)
        return RepairAttemptRecord(attempt_n, failure, rca, proposal, apply_result, post_verify_passed, evidence)

    def _finalize(
        self,
        session_dir: Path,
        status: RepairLoopStatus,
        attempts: list[RepairAttemptRecord],
        error_message: str | None,
        *,
        pre_existing_violations: list[VerificationFailureReport] | None = None,
        unrepairable_violations: list[VerificationFailureReport] | None = None,
        remaining_violations: list[VerificationFailureReport] | None = None,
        partial_success_patches: list[str] | None = None,
        baseline_ref: str | None = None,
        reason: str = "",
        blocked_test_paths: list[str] | None = None,
        test_defect_claim: list[dict] | None = None,
    ) -> RepairLoopOutcome:
        pre_existing = list(pre_existing_violations or [])
        unrepairable = list(unrepairable_violations or [])
        remaining = list(remaining_violations or [])
        patches = list(partial_success_patches or [])
        blocked = list(blocked_test_paths or [])
        claims = list(test_defect_claim or [])
        self.history.finalize(
            session_dir,
            status,
            {
                "reason": reason or status,
                "baseline_ref": baseline_ref,
                "partial_success_patches": patches,
                "pre_existing_violations": pre_existing,
                "unrepairable_violations": unrepairable,
                "remaining_violations": remaining,
                # F7 — structured routing fields on final_status.yaml. A
                # defective-test-transcription terminal carries the blocked test
                # paths / the legal claim so the greenfield route can re-derive
                # them from the design (never trusting the claim).
                "blocked_test_paths": blocked,
                "test_defect_claim": claims,
            },
        )
        return RepairLoopOutcome(
            status,
            attempts,
            session_dir,
            error_message,
            pre_existing,
            unrepairable,
            remaining,
            patches,
            baseline_ref,
            reason or status,
            blocked,
            claims,
        )

    def _history_dir(self) -> Path:
        history_dir = Path(self.config.history_dir)
        if history_dir.is_absolute():
            return history_dir
        return self.project_root / history_dir

    def _load_codd_yaml(self) -> dict:
        try:
            return load_project_config(self.project_root)
        except (FileNotFoundError, ValueError):
            return {}

    def _retry_out_of_scope_analysis(
        self,
        analyze: Callable[..., RootCauseAnalysis],
        rca: RootCauseAnalysis,
        failure: VerificationFailureReport,
        dag: DAG,
        codd_yaml: Mapping[str, Any],
        analysis_kwargs: dict[str, Any],
        evidence: dict,
    ) -> tuple[RootCauseAnalysis, dict[str, str] | None]:
        try:
            paths = self._candidate_paths(rca, dag)
            if not any(map(_normalize, paths)) or any(self._in_scope_paths(paths, failure, rca, codd_yaml)):
                return rca, None

            implementation_paths = self._retry_implementation_paths(rca, failure, dag, codd_yaml)
            retry_context = (
                f"{analysis_kwargs['repair_context']}\n\n"
                "The automatic patch scope guard rejected every target selected by the previous "
                "affected_nodes. Analyze again and identify the implementation responsible for the "
                "observed failure. You may use project-relative paths in affected_nodes.\n"
                f"Previous affected_nodes: {json.dumps(rca.affected_nodes)}\n"
                f"Editable implementation paths from the DAG:\n{json.dumps(implementation_paths)}"
            )
            evidence["analysis_retried"] = True
            missing_before = len(evidence["missing"])
            retry = analyze(failure, dag, **(analysis_kwargs | {"repair_context": retry_context}))

            # History records post-call write failures as missing evidence.
            if len(evidence["missing"]) != missing_before:
                evidence["analysis_retry_error"] = HistoryUnavailableError.__name__
                return rca, None

            paths = self._candidate_paths(retry, dag)
            in_scope = set(self._in_scope_paths(paths, failure, retry, codd_yaml))
            if in_scope:
                loaded = list(self._read_affected_files(paths))
                if any(raw_path in in_scope for raw_path, _, _ in loaded):
                    return retry, {relative: content for _, relative, content in loaded}
        except Exception as exc:  # Any failure in the optional retry leaves the first answer usable.
            evidence["analysis_retry_error"] = type(exc).__name__
        return rca, None

    def _in_scope_paths(
        self, paths: list[str], failure: VerificationFailureReport, rca: RootCauseAnalysis,
        codd_yaml: Mapping[str, Any],
    ) -> Iterator[str]:
        classify = _scope_path_checker(failure, rca, codd_yaml)
        for raw_path in paths:
            path = self._relative_scope_path(raw_path)
            if path and classify(path) is None:
                yield raw_path

    def _relative_scope_path(self, raw_path: str) -> str:
        # Attribution and the scope guard compare names, including symlink names.
        # The proposal loader separately resolves and confines paths before reading.
        path = _normalize(raw_path)
        candidate = Path(path)
        if not candidate.is_absolute():
            return path
        root = self.project_root.absolute()
        if not candidate.is_relative_to(root):
            root = root.resolve()
        return candidate.relative_to(root).as_posix() if candidate.is_relative_to(root) else ""

    def _retry_implementation_paths(
        self, rca: RootCauseAnalysis, failure: VerificationFailureReport, dag: DAG, codd_yaml: Mapping[str, Any],
    ) -> list[str]:
        scan = codd_yaml.get("scan")
        source_dirs = scan.get("source_dirs", ["src/"]) if isinstance(scan, Mapping) else ["src/"]
        if not isinstance(source_dirs, (list, tuple)):
            return []
        source_roots = [self._resolve_project_file(str(path)) for path in source_dirs]
        project_root = self.project_root.resolve()
        evidence_paths = {project_relative_path(self.project_root, raw) for raw in failure.evidence_nodes}
        paths: set[str] = set()
        for node in dag.nodes.values():
            if node.kind in {"test_file", "verification_test", "design_doc", "deployment_doc"}:
                continue
            if node.kind == "common" and "frontmatter" in node.attributes:
                continue
            raw_path = node.path or node.attributes.get("path")
            resolved = self._resolve_project_file(str(raw_path)) if raw_path else None
            if resolved is None:
                continue
            try:
                mode = resolved.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not S_ISREG(mode) or not any(root is not None and resolved.is_relative_to(root) for root in source_roots):
                continue
            path = self._relative_scope_path(str(raw_path))
            resolved_path = resolved.relative_to(project_root).as_posix()
            if not path or any(
                name in evidence_paths or _is_test_file(name) or _is_oracle_artifact(name) or is_test_path(name)
                for name in (path, resolved_path)
            ):
                continue
            # Check both names so an alias cannot obscure a protected artifact.
            classify = _scope_path_checker(failure, replace(rca, affected_nodes=[path, resolved_path]), codd_yaml)
            if classify(path) is None and classify(resolved_path) is None:
                paths.add(path)
        return sorted(paths)

    def _auto_scope_decision(
        self,
        codd_yaml: Mapping[str, Any] | None,
        proposal: RepairProposal,
        failure: VerificationFailureReport,
        rca: RootCauseAnalysis,
    ) -> Any | None:
        """Run the AUTO-mode patch-scope guard, or ``None`` when not in auto mode.

        Only unattended AUTO approval can apply a repair with no human in the
        loop, so the scope guard runs exactly there. ``required`` /
        ``per_attempt`` keep their human gate (which already saw the file list in
        the approval message) and are not second-guessed by this validator.
        """
        if str(self.config.approval_mode or "required") != "auto":
            return None
        return evaluate_auto_patch_scope(
            proposal,
            failure,
            rca,
            project_root=self.project_root,
            codd_yaml=codd_yaml,
        )

    def _propose_fix(
        self,
        engine: Any,
        rca: RootCauseAnalysis,
        file_contents: dict[str, str],
        failure: VerificationFailureReport,
        **context: Any,
    ) -> RepairProposal:
        """Call the engine's ``propose_fix``, threading F3 evidence when supported.

        The picked failure's ``error_messages`` (expected-vs-received + call shape)
        and the read-only evidence files (attribution ``evidence_nodes``) are the
        localization signal. They are passed ONLY to engines whose ``propose_fix``
        accepts them (detected via signature); a legacy two-argument engine is
        called exactly as before, so third-party engines keep working unchanged.
        """
        error_messages = [str(message) for message in (failure.error_messages or [])]
        evidence = self._load_evidence_file_contents(failure)
        try:
            params = inspect.signature(engine.propose_fix).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if accepts_var_kw or "error_messages" in params:
            kwargs["error_messages"] = error_messages
        if accepts_var_kw or "evidence" in params:
            kwargs["evidence"] = evidence
        kwargs.update(_supported_kwargs(engine.propose_fix, **context))
        if kwargs:
            return engine.propose_fix(rca, file_contents, **kwargs)
        return engine.propose_fix(rca, file_contents)

    def _declared_evidence_paths(self, failure: VerificationFailureReport, dag: DAG, config: Any) -> dict[str, str]:
        paths: dict[str, str] = {}
        for identifier in failure.failed_nodes:
            node = dag.nodes.get(identifier)
            raw = (node.path or node.attributes.get("path")) if node is not None else identifier
            if raw:
                paths[str(raw)] = "target"
        for raw in failure.evidence_nodes:
            paths[str(raw)] = "immutable_test"
        for identifier in design_closure_node_ids(dag, failure.failed_nodes):
            node = dag.nodes[identifier]
            raw = node.path or node.attributes.get("path")
            if raw:
                paths[str(raw)] = "canonical_design"
        config_dir = find_codd_dir(self.project_root)
        if config_dir is not None:
            paths[str(config_dir / "codd.yaml")] = "immutable_config"
        # Existing profile descriptors own manifest/lock naming; no language
        # table, directory traversal or new project setting in repair core.
        from codd.languages.contract import resolve_language_contract
        try:
            contract = resolve_language_contract(config)
            if contract is not None and contract.profile.toolchain is not None:
                toolchain = contract.profile.toolchain
                paths[toolchain.manifest.path] = "immutable_config"
                for item in toolchain.dependency_integrity_files:
                    paths[item.path] = "immutable_config"
        except (KeyError, ValueError, TypeError):
            pass  # missing profile is unknown, not a new verification gate
        return paths

    def _load_affected_file_contents(self, rca: RootCauseAnalysis, dag: DAG) -> dict[str, str]:
        paths = self._candidate_paths(rca, dag)
        return {relative: content for _, relative, content in self._read_affected_files(paths)}

    def _read_affected_files(self, paths: list[str]) -> Iterator[tuple[str, str, str]]:
        for raw_path in paths:
            resolved = self._resolve_project_file(raw_path)
            if resolved is None or not resolved.is_file():
                continue
            relative = resolved.relative_to(self.project_root.resolve(strict=False))
            yield raw_path, str(relative), resolved.read_text(encoding="utf-8")

    def _load_evidence_file_contents(self, failure: VerificationFailureReport) -> dict[str, str]:
        """Read-only evidence file contents (the failing test files) for the F3
        propose prompt. Path-jailed exactly like the affected-file loader; a
        missing / out-of-root evidence path is silently dropped. These are context
        for localization only — NEVER edit targets."""
        contents: dict[str, str] = {}
        for raw_path in getattr(failure, "evidence_nodes", None) or []:
            resolved = self._resolve_project_file(str(raw_path))
            if resolved is None or not resolved.is_file():
                continue
            relative = resolved.relative_to(self.project_root.resolve(strict=False))
            contents[str(relative)] = resolved.read_text(encoding="utf-8")
        return contents

    def _candidate_paths(self, rca: RootCauseAnalysis, dag: DAG) -> list[str]:
        paths: list[str] = []
        for item in rca.affected_nodes:
            node = dag.nodes.get(item)
            if node is not None:
                path = node.path or node.attributes.get("path")
                if path:
                    paths.append(str(path))
                    continue
            paths.append(item)
        return paths

    def _resolve_project_file(self, raw_path: str) -> Path | None:
        """Resolve an RCA file path inside the project (unified path-escape jail).

        These contents are fed to the repair engine's RCA / propose-fix
        (check-adjacent), so confinement is unified on the one symlink-resolving
        ``path_safety`` closure (:func:`resolve_project_path`) instead of an
        independent string ``..`` + ``resolve`` reimplementation. An absolute /
        ``../`` / in-root-symlink path that escapes the tree resolves to ``None``
        and is dropped, so no out-of-root file enters the repair context.
        """
        return resolve_project_path(self.project_root, raw_path)

    def _capture_current_head(self) -> str:
        completed = subprocess.run(
            ["git", "-C", str(self.project_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode == 0:
            value = completed.stdout.strip()
            if value:
                return value
        return "HEAD"

    def _classify_violations(
        self,
        violations: list[VerificationFailureReport],
        baseline_ref: str | None,
    ) -> RepairabilityClassification:
        try:
            raw = self.repairability_classifier.classify(violations, baseline_ref=baseline_ref)
        except TypeError:
            raw = self.repairability_classifier.classify(violations)
        return _coerce_classification(raw)

    def _terminal_reason(
        self, violations: list[VerificationFailureReport], dag: DAG
    ) -> str:
        """Deterministic terminal-reason LABEL for an already-RED exhaustion.

        Rides the structured ``reason`` field: returns ``TEST_CONTRACT_OVERREACH``
        when the failing assertions' surface tokens are PROVABLY absent from the
        design closure + producer files (generation overreach, not an impl bug),
        else the default ``ALL_REMAINING_UNREPAIRABLE_OR_PRE_EXISTING``. This is a
        label ONLY — it never edits a test, never changes patch scope, and never
        alters the RED/GREEN outcome; it is consulted only where the loop already
        terminates RED with nothing left to repair.
        """
        return classify_terminal_reason(violations, dag, self.project_root)

    def _pick_primary_violation(self, violations: list[VerificationFailureReport], dag: DAG) -> VerificationFailureReport:
        try:
            picked = self.primary_picker.pick(violations, dag=dag)
        except TypeError:
            try:
                picked = self.primary_picker.pick(violations, dag)
            except TypeError:
                picked = self.primary_picker.pick(violations)
        return _coerce_violation_report(picked, violations[0])


#: The verify verdict class the contract executor stamps on a not-green test run
#: (``verify_runner._tuple_from_execution``). F7's guard-event channel (T1) only
#: routes a defective TEST TRANSCRIPTION for this class — a red test-command run —
#: never a structural / typecheck / other failure.
_CONTRACT_NOT_GREEN = "verify_contract_not_green"


def _blocked_test_paths_from_scope(scope: Any, failure: VerificationFailureReport) -> list[str]:
    """F7 (T1): the blocked test paths when a scope rejection is a PURE test block.

    Returns the offending paths ONLY when (a) the primary failure is
    ``verify_contract_not_green`` and (b) EVERY offending path fell under the
    scope guard's test-file rule — i.e. it is a test file that is neither an
    oracle/gate-control artefact (rule 1) nor a stack-contract artefact (rule 0).
    A MIXED proposal (any non-test / oracle / stack offender) returns ``[]`` and
    stays a hard terminal. The scope guard itself is byte-unchanged; this only
    RE-READS its published ``offending_paths`` with the guard's own recognizers.
    """
    if str(getattr(failure, "failure_class", "") or "") != _CONTRACT_NOT_GREEN:
        return []
    offending = list(getattr(scope, "offending_paths", None) or [])
    if not offending:
        return []
    for path in offending:
        if not _is_test_file(path):
            return []
        if _is_oracle_artifact(path) or _is_stack_contract_artifact(path):
            return []
    return list(offending)


def _claim_files(claim: list[dict]) -> list[str]:
    """The ``file`` paths named by a ``test_defect_claim`` (deduped, order-stable)."""
    seen: set[str] = set()
    files: list[str] = []
    for entry in claim:
        if not isinstance(entry, Mapping):
            continue
        path = str(entry.get("file") or "").strip()
        if path and path not in seen:
            seen.add(path)
            files.append(path)
    return files


def _proposal_files(proposal: RepairProposal) -> list[str]:
    return [patch.file_path for patch in proposal.patches]


def _applied_patch_files(apply_result: ApplyResult, proposal: RepairProposal) -> list[str]:
    if apply_result.applied_patches:
        return list(apply_result.applied_patches)
    return _proposal_files(proposal)


def _classified_work_status(
    applied_patch_files: list[str],
    pre_existing: list[VerificationFailureReport],
    unrepairable: list[VerificationFailureReport],
) -> RepairLoopStatus:
    # F6 (status honesty): PARTIAL_SUCCESS is honest ONLY when at least one patch
    # was actually applied. A run that repaired nothing — zero applied patches,
    # only pre-existing / unrepairable violations left — is a FAILURE status, not
    # a partial success. ``pre_existing`` / ``unrepairable`` are kept in the
    # signature for call-site symmetry but no longer promote a patch-less run.
    return "PARTIAL_SUCCESS" if applied_patch_files else "REPAIR_FAILED"


_DEFAULT_ENGINE_FAILURE_STRIKES = 3


def _engine_failure_strikes(codd_yaml: Mapping[str, Any] | None) -> int:
    """Consecutive engine-failure strikes on one violation key before it is ruled
    unrepairable (F2). Read from ``repair.engine_failure_strikes`` (default 3); a
    non-positive or non-integer value falls back to the default."""
    repair = codd_yaml.get("repair") if isinstance(codd_yaml, Mapping) else None
    if isinstance(repair, Mapping) and "engine_failure_strikes" in repair:
        try:
            value = int(repair.get("engine_failure_strikes"))
        except (TypeError, ValueError):
            return _DEFAULT_ENGINE_FAILURE_STRIKES
        return value if value >= 1 else _DEFAULT_ENGINE_FAILURE_STRIKES
    return _DEFAULT_ENGINE_FAILURE_STRIKES


def _default_repairability_classifier(config: RepairLoopConfig | None = None) -> Any:
    try:
        from codd.repair.repairability_classifier import NullClassifier, RepairabilityClassifier
    except (ImportError, AttributeError):
        return NullRepairabilityClassifier()

    if config is None or config.llm_client is None or config.repo_path is None:
        return NullClassifier()

    return RepairabilityClassifier(
        llm_client=config.llm_client,
        repo_path=config.repo_path,
    )


def _default_primary_picker() -> Any:
    try:
        from codd.repair.primary_picker import PrimaryPicker
    except (ImportError, AttributeError):
        return FirstViolationPicker()
    return PrimaryPicker()


def _verification_passed(verify_result: Any) -> bool:
    if isinstance(verify_result, Mapping):
        return bool(verify_result.get("passed"))
    if hasattr(verify_result, "passed"):
        return bool(getattr(verify_result, "passed"))
    return bool(verify_result)


def _verification_failure(verify_result: Any) -> VerificationFailureReport | None:
    failure = verify_result.get("failure") if isinstance(verify_result, Mapping) else getattr(verify_result, "failure", None)
    return failure if isinstance(failure, VerificationFailureReport) else None


def _violations_from_verify_result(
    verify_result: Any,
    *,
    fallback: VerificationFailureReport,
) -> list[VerificationFailureReport]:
    if verify_result is None:
        return [fallback]
    raw_violations = _value(verify_result, "violations")
    if isinstance(raw_violations, list):
        converted = [_coerce_violation_report(item, fallback) for item in raw_violations]
        if converted:
            return converted
    raw_failures = _value(verify_result, "failures")
    if isinstance(raw_failures, list) and raw_failures:
        return [_coerce_violation_report(item, fallback) for item in raw_failures]
    failure = _verification_failure(verify_result)
    return [failure or fallback]


def _coerce_violation_report(value: Any, fallback: VerificationFailureReport) -> VerificationFailureReport:
    if isinstance(value, VerificationFailureReport):
        return value
    if isinstance(value, Mapping):
        check_name = str(value.get("check_name") or fallback.check_name)
        message = str(value.get("message") or value.get("error_message") or "")
        messages = value.get("error_messages")
        error_messages = [str(item) for item in messages] if isinstance(messages, list) else [message or _fallback_message(fallback)]
        details = value.get("details")
        failed_nodes = _string_list(value.get("failed_nodes")) or _node_refs(details) or list(fallback.failed_nodes)
        snapshot = value.get("dag_snapshot") if isinstance(value.get("dag_snapshot"), dict) else fallback.dag_snapshot
        timestamp = str(value.get("timestamp") or fallback.timestamp or _timestamp())
        failure_class = _attr_or_detail(value, details, "failure_class", str, fallback.failure_class)
        code_addressable = _attr_or_detail(value, details, "code_addressable", bool, fallback.code_addressable)
        evidence_nodes = _evidence_nodes(value, details, fallback)
        return VerificationFailureReport(
            check_name, failed_nodes, error_messages, snapshot, timestamp, failure_class, code_addressable, evidence_nodes
        )
    check_name = str(getattr(value, "check_name", fallback.check_name) or fallback.check_name)
    message = str(getattr(value, "message", "") or "")
    messages = getattr(value, "error_messages", None)
    error_messages = [str(item) for item in messages] if isinstance(messages, list) else [message or _fallback_message(fallback)]
    details = getattr(value, "details", None)
    failed_nodes = _string_list(getattr(value, "failed_nodes", None)) or _node_refs(details) or list(fallback.failed_nodes)
    snapshot = getattr(value, "dag_snapshot", None)
    dag_snapshot = snapshot if isinstance(snapshot, dict) else fallback.dag_snapshot
    timestamp = str(getattr(value, "timestamp", None) or fallback.timestamp or _timestamp())
    failure_class = _attr_or_detail(value, details, "failure_class", str, fallback.failure_class)
    code_addressable = _attr_or_detail(value, details, "code_addressable", bool, fallback.code_addressable)
    evidence_nodes = _evidence_nodes(value, details, fallback)
    return VerificationFailureReport(
        check_name, failed_nodes, error_messages, dag_snapshot, timestamp, failure_class, code_addressable, evidence_nodes
    )


def _evidence_nodes(value: Any, details: Any, fallback: VerificationFailureReport) -> list[str]:
    """Read-only evidence paths (failing test files) from the verify result, so F3
    can thread them into the propose prompt. Read from the top-level field, else
    the runner's ``details['evidence_nodes']``, else the fallback's. Kept separate
    from ``failed_nodes`` — evidence is never an edit target."""
    direct = _string_list(_value(value, "evidence_nodes"))
    if direct:
        return direct
    if isinstance(details, Mapping):
        from_details = _string_list(details.get("evidence_nodes"))
        if from_details:
            return from_details
    return list(fallback.evidence_nodes)


def _attr_or_detail(value: Any, details: Any, key: str, cast: Callable[[Any], Any], default: Any) -> Any:
    """Read ``key`` from the object/mapping, else from its ``details``, else default.

    Lets B0's ``failure_class``/``code_addressable`` survive coercion whether the
    verify result exposes them as top-level fields (VerificationFailureReport) or
    only inside ``details`` (the runner's VerificationFailure).
    """
    direct = _value(value, key)
    if direct not in (None, ""):
        return cast(direct)
    if isinstance(details, Mapping) and details.get(key) not in (None, ""):
        return cast(details.get(key))
    return default


def _coerce_classification(value: Any) -> RepairabilityClassification:
    if isinstance(value, RepairabilityClassification):
        return value
    if isinstance(value, Mapping):
        return RepairabilityClassification(
            repairable=list(value.get("repairable") or []),
            pre_existing=list(value.get("pre_existing") or []),
            unrepairable=list(value.get("unrepairable") or []),
        )
    repairable = getattr(value, "repairable", None)
    pre_existing = getattr(value, "pre_existing", None)
    unrepairable = getattr(value, "unrepairable", None)
    if repairable is None and pre_existing is None and unrepairable is None:
        return RepairabilityClassification(repairable=list(value or []))
    return RepairabilityClassification(
        repairable=list(repairable or []),
        pre_existing=list(pre_existing or []),
        unrepairable=list(unrepairable or []),
    )


def _value(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item]


def _fallback_message(fallback: VerificationFailureReport) -> str:
    return str(fallback.error_messages[0]) if fallback.error_messages else "verification failed"


def _node_refs(value: Any) -> list[str]:
    refs: list[str] = []
    _collect_node_refs(value, refs)
    return _dedupe(refs)


def _collect_node_refs(value: Any, refs: list[str]) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in {"node", "node_id", "from_id", "to_id", "from_node", "to_node", "design_doc"}:
                if isinstance(item, str) and item:
                    refs.append(item)
            elif key in {"missing_impl_files", "dangling_refs", "unreachable_nodes", "failed_nodes"}:
                if isinstance(item, list):
                    refs.extend(str(entry) for entry in item if isinstance(entry, str) and entry)
            else:
                _collect_node_refs(item, refs)
    elif isinstance(value, list):
        for item in value:
            _collect_node_refs(item, refs)


def _dedupe(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _merge_violations(
    existing: list[VerificationFailureReport],
    additions: list[VerificationFailureReport],
) -> list[VerificationFailureReport]:
    merged = list(existing)
    seen = {_violation_key(item) for item in merged}
    for violation in additions:
        key = _violation_key(violation)
        if key in seen:
            continue
        seen.add(key)
        merged.append(violation)
    return merged


def _without_violation(
    violations: list[VerificationFailureReport],
    removed: VerificationFailureReport,
) -> list[VerificationFailureReport]:
    removed_key = _violation_key(removed)
    return [violation for violation in violations if _violation_key(violation) != removed_key]


def _violation_key(violation: VerificationFailureReport) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    return (
        violation.check_name,
        tuple(violation.failed_nodes),
        tuple(violation.error_messages),
    )


def _strike_key(violation: VerificationFailureReport) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Identity of a failure across verify runs, for the strike counter only.

    A runner's summary can name each failing case on its own ``FAILED <case>``
    line and follow the name with text that changes from run to run. When such
    lines are present, the named cases identify the failure; otherwise the full
    message does, exactly as ``_violation_key``. The name is never shortened
    below the case itself: two different failures must not share a key, while a
    key that is too specific only restores the previous per-run counting.
    """
    cases: set[str] = set()
    for message in violation.error_messages:
        for line in str(message).splitlines():
            text = line.strip()
            if text.startswith("FAILED "):
                cases.add(_named_case(text))
    identity = tuple(sorted(cases)) if cases else tuple(violation.error_messages)
    return (violation.check_name, tuple(violation.failed_nodes), identity)


def _named_case(line: str) -> str:
    """``FAILED <case> - <reason>`` -> ``FAILED <case>``; a `` - `` inside the
    case's own bracketed parameters belongs to the name and is kept."""
    depth = 0
    for index, char in enumerate(line):
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(0, depth - 1)
        elif depth == 0 and line.startswith(" - ", index):
            return line[:index]
    return line


def _open_violations(
    violations: list[VerificationFailureReport],
    strikes: Mapping[tuple[str, tuple[str, ...], tuple[str, ...]], int],
    limit: int,
) -> list[VerificationFailureReport]:
    """The violations not yet ruled unrepairable by strikes."""
    return [item for item in violations if strikes.get(_strike_key(item), 0) < limit]


def _positive_attempts(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 10


def _supported_kwargs(method: Any, *, explicit_only: tuple[str, ...] = (), **values: Any) -> dict[str, Any]:
    """Optional context must not break pre-evidence third-party engines."""
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return {}
    for key in explicit_only:
        param = parameters.get(key)
        if param is None or param.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
            values.pop(key, None)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return values
    return {key: value for key, value in values.items() if key in parameters
            and parameters[key].kind is not inspect.Parameter.POSITIONAL_ONLY}


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_plain_data(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return _to_plain_data(asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _to_plain_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_plain_data(item) for item in value]
    if isinstance(value, tuple):
        return [_to_plain_data(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_to_plain_data(item) for item in value)
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__"):
        return {str(key): _to_plain_data(item) for key, item in vars(value).items()}
    return value


__all__ = [
    "FirstViolationPicker",
    "NullRepairabilityClassifier",
    "RepairAttemptRecord",
    "RepairabilityClassification",
    "RepairLoop",
    "RepairLoopConfig",
    "RepairLoopOutcome",
    "RepairLoopStatus",
]
