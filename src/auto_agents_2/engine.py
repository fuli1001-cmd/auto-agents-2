from __future__ import annotations

import asyncio
import os
import re
import shlex
from contextlib import nullcontext
from contextvars import ContextVar
from itertools import count
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import quote

from . import prototype_admission
from .action_authority import GATES
from .approvals import APPROVAL_CONTEXT_VERSION, PrototypeApprovals, prototype_identity
from .artifacts import ArtifactStore
from .builds import (
    BUILD_CONTRACT_VERSION,
    command_hashes,
    runtime_commands,
    verification_commands,
)
from .config import ConfigStore
from .context import ContextBuilder
from .convergence import Convergence
from .decisions import DecisionService
from .delivery import DeliveryCoordinator, RuntimeVerificationError
from .design import (
    PROTOTYPE_BROWSER_VERSION,
    DesignCatalog,
    PreviewServer,
    browser_environment,
    inspect_application,
    inspect_prototype,
)
from .design_documents import DesignDocuments
from .environment import Environment, EnvironmentManager
from .errors import (
    PROTOTYPE_BROWSER_INTERRUPTED,
    AA2Error,
    ControllerContractError,
    DependencyResolutionError,
    EnvironmentCommandError,
    IncompleteIteration,
    InvalidStructuredResponse,
    PatchRepairExhausted,
    PolicyViolation,
    PostCommitError,
    ProtectedChange,
    PrototypeBrowserError,
    ProviderError,
    RecoveryPathExhausted,
    RecoveryStopped,
    RetryableInfrastructureError,
    ToolchainUnavailable,
    VerificationPreparationError,
)
from .evidence import CHECKER_VERSION, invocation_identity, reusable
from .evidence_admission import (
    admission_context,
    admission_record,
    capability_catalog,
    current_catalog,
    validate_admission_review,
    validate_obligations,
)
from .faults import (
    ApprovalBoundary,
    HumanIntervention,
    HumanRequirement,
    InternalWorkflowError,
    StateConflict,
    known_exception,
)
from .interaction import choice_spec, external_retry_choices, interactive_question, is_prototype_approval, question_text
from .issues import IssueLedger
from .review_completion import ReviewCompletionStopped
from .models import (
    CheckResult,
    DocumentResult,
    EvidencePlanReview,
    ImplementationResult,
    IntakeResult,
    PlanResult,
    ReviewResult,
    parse_intake,
    parse_plan,
)
from .patch_repair import PatchRepairService
from .plan_review_recovery import PlanReviewRecovery
from .plan_revision import materialize_plan
from .planning import ready_batch, validate_plan
from .preview_evidence import PreviewEvidence
from .ui_comparison import MAPPING, PLAN_WIRE, UIComparison
from .profiles import ProjectProfile
from .progress import observe_activity, safe_event
from .proposal_recovery import ProposalRecovery
from .prototype_contract import design_selection_feedback, prototype_context, prototype_output_contract
from .acceptance_clauses import VERSION as ACCEPTANCE_VERSION, validate_schedule
from .prototype_reentry import PrototypeReentry
from .prototype_review import (
    PrototypeReview,
    rejection,
    review_basis,
    review_valid,
    validate_provider_review,
)
from .provider_admission import require_supported_ordinary_selection, select_provider
from .providers import ORDINARY_EXECUTION_PROTOCOL, Agent, ProviderRouter
from .recovery import (
    ExecutionContract,
    FailureRecord,
    RecoveryNeeded,
    check_failure,
    request_from,
)
from .recovery_controller import RecoveryController
from .recovery_identity import invocation_contract
from .recovery_policy import RecoveryPolicy
from .replanning import browser_criteria, check_criteria
from .requirements import (
    capture,
    save_interactive_requirements,
    validate_coverage,
    validate_requirements_text,
)
from .research import ResearchService
from .research_acquisition import CONTEXT as RESEARCH_ACQUISITION_CONTEXT
from .research_acquisition import (
    ResearchAcquisitionRecovery,
    ResearchRecoveryDocument,
    replan_invalid_source_urls,
)
from .research_contract import research_output_contract, validate_research_output
from .resources import ResourceManager
from .review_authority import InvalidAuthorityReview
from .review_evidence import ReviewEvidence, consumer_key, review_consumer
from .sandbox import SandboxRunner
from .source_history import SourceHistory
from .stage_responsibilities import prepare_reentry, validate_stage_writes
from .store import Store
from .task_baselines import refresh_task_baseline
from .test_reports import test_runner
from .toolchain import ToolchainPreflight
from .util import atomic_write, digest, file_lock, identifier, scrub_text
from .verification import (
    VerificationRefreshNeeded,
    VerificationService,
    passed,
    verification_operation,
)
from .visual_design import UI_PURPOSES, UIDesign, VisualBriefStale, validate_brief
from .workflow_authority import WorkflowAuthority
from .workspace import (
    WorkspaceManager,
    apply_prepared,
    git,
    legacy_tree_hash,
    path_allowed,
    prepare_changes,
    prepared_before_hash,
    tree_hash,
    validate_prepared,
)

STAGES = list(GATES)
_SAME_PROVIDER_DESIGN_RESUME = ContextVar("aa2_same_provider_design_resume", default=None)


class Replan(AA2Error):
    def __init__(self, stage: str, reason: str, *, supersede_keys=(), design_rejection=None, diagnostic=None,
                 repair_review=None, prototype_failure=None, study_rejection=None):
        self.stage, self.reason = stage, reason
        self.diagnostic = diagnostic
        self.repair_review = repair_review
        self.prototype_failure = prototype_failure
        self.study_rejection = study_rejection
        self.supersede_keys = list(supersede_keys)
        self.design_rejection = design_rejection
        super().__init__(reason)


class WorkflowEngine:
    def __init__(self, project: Path, *, agent: Agent | None = None,
                 sandbox: SandboxRunner | None = None,
                 question_handler: Callable[[dict], Awaitable[str]] | None = None):
        self.project = project.resolve()
        self.config = ConfigStore(self.project)
        self.store = Store(self.project)
        cfg = self.config.load()
        self.sandbox = sandbox or SandboxRunner(self.store.root, cfg.sandbox_binary)
        self.agent = agent or ProviderRouter(self.config, self.store, self.sandbox)
        self.artifacts = ArtifactStore(self.store.root)
        self.approvals = PrototypeApprovals(self.store, self.artifacts,
                                            document_reader=lambda value: self.authority.document_text(value))
        self.workspaces = WorkspaceManager(self.project)
        self.contexts = ContextBuilder(self.config.load().sensitive_paths)
        self.patch_repair = PatchRepairService(self)
        self.resources = ResourceManager(self.store, cfg.cleanup)
        from .storage_space import StorageMonitor
        self.storage = StorageMonitor(self.store.root)
        self._storage_status = None
        self._active_check_batches = 0
        self.environments = EnvironmentManager(self.config, self.sandbox)
        self.toolchain = ToolchainPreflight(self.config, self.sandbox)
        self.verifier = VerificationService(self.store.root, self.sandbox, self.resources)
        self.delivery = DeliveryCoordinator(self.store, self.workspaces, self.resources, self.environments,
                                            self._reintegrate_delivery, self._runtime_checks,
                                            browser_version=lambda: self.browser_check_version(),
                                            final_evidence=self._delivery_final_evidence)
        self.question_handler = question_handler
        self.question_lock = asyncio.Lock()
        self.recovery = RecoveryController(self)
        self.convergence = Convergence(self.store, self.config)
        self.decisions = DecisionService(self)
        self.recovery_policy = RecoveryPolicy(self)
        self.authority = WorkflowAuthority(self)
        from .authoring import AuthoringService, EngineAuthorAgent
        self.authoring = AuthoringService(self.store, self.resources, EngineAuthorAgent(self))
        browser_environment(self.store.root / "cache/browsers")

    async def start(self, source: str | None = None, provider: str | None = None, run_id: str | None = None, *,
                    allow_resume: bool = True, requirements_text: str | None = None, stop_after: str | None = None,
                    design_choice: str | None = None):
        if design_choice not in (None, "auto", "reference", "sample"):
            raise AA2Error("设计模式可选 auto、reference 或 sample。")
        from . import coverage_rereview, research_rereview
        from .design_rejection import hold_unconsented_rejection, start_corrected_design

        if stop_after not in {None, "provider_research", "prototype"}:
            raise AA2Error("This invocation can stop only after provider_research or prototype")
        if requirements_text is not None and (source is not None or run_id is not None):
            raise AA2Error("需求文本不能与需求文件或恢复迭代 ID 同时提供")
        new_iteration = source is not None or requirements_text is not None
        # Admission check precedes source reads and provider persistence.
        if new_iteration and self.store.current(unfinished=True):
            raise IncompleteIteration(f"上一轮迭代尚未完成。请先执行：aa2 run --project {self.project}")
        if requirements_text is not None:
            validate_requirements_text(requirements_text)
        from .ordinary_managed_launch import controller_lock
        with controller_lock(self.store.root):
            # Another controller may have admitted a run since the first check.
            if new_iteration and self.store.current(unfinished=True):
                raise IncompleteIteration(f"上一轮迭代尚未完成。请先执行：aa2 run --project {self.project}")
            if not allow_resume and not new_iteration:
                attached = self.store.run(run_id) if run_id else self.store.current()
                if attached and (attached["status"] == "PAUSED" or self.store.get(attached["id"], "control/cancel")):
                    return attached
            startup_config = self.config.load()
            requested = None
            coverage_recovery = None
            if not new_iteration:
                requested = self.store.run(run_id) if run_id else self.store.current()
                if requested and requested["status"] in {"SUCCEEDED", "CANCELLED"}:
                    return requested
                if requested:
                    held = hold_unconsented_rejection(self, requested)
                    if held is not None:
                        return held
                    try:
                        prototype_admission.resolve(self.store, self.artifacts, requested["id"])
                    except prototype_admission.Blocked as exc:
                        return self._pause_prototype_admission(requested["id"], exc)
                    reentry = await start_corrected_design(self, requested, provider=provider,
                                                           allow_resume=allow_resume, stop_after=stop_after)
                    if reentry is not None:
                        return reentry
                    rereview = await research_rereview.startup(self, requested, provider=provider, allow_resume=allow_resume)
                    if rereview is not None:
                        return rereview
                    try:
                        coverage_recovery = coverage_rereview.startup(self, requested["id"], provider=provider)
                    except coverage_rereview.Paused as exc:
                        return self._pause_coverage_rereview(requested["id"], exc)
                    if coverage_recovery is coverage_rereview.RECONCILED:
                        return requested
            startup_config.require_current_provider_settings()
            if isinstance(self.agent, ProviderRouter):
                if not new_iteration and requested is None:
                    raise AA2Error("尚无可恢复迭代，请通过 --requirements 提供原始需求")
                selected = select_provider(startup_config, provider)
                require_supported_ordinary_selection(selected)
            if provider is not None and new_iteration:
                self.config.resolve_ordinary("clarify", provider, config=startup_config)
            self.store.migrate()
            self.sandbox.reap_orphans()
            self.resources.recover_disposable()
            self.resources.finish_pending()
            if requirements_text is not None:
                source = str(save_interactive_requirements(self.store.root, requirements_text))
            same_provider_revision = None
            if provider:
                if requested and isinstance(self.agent, ProviderRouter) and provider == startup_config.active_provider:
                    from .ordinary_coverage_recovery import remember_v1_design_reselection

                    remember_v1_design_reselection(self.store, requested["id"], provider, startup_config.config_revision)
                old, new = self.config.activate(provider)
                self.store.event(None, "provider.changed", {"from": old, "to": new, "reason": "explicit"})
                if requested and old == new == provider == startup_config.active_provider:
                    same_provider_revision = startup_config.config_revision
            if source is not None:
                if not source.startswith(("http://", "https://")):
                    source = str(Path(source).expanduser().resolve())
                run = self.store.admit(source, self.config.load().model_dump(mode="json"), original_project=self.project)
            else:
                run = self.store.run(run_id) if run_id else self.store.current()
                if not run:
                    raise AA2Error("尚无可恢复迭代，请通过 --requirements 提供原始需求")
                if run["status"] in {"SUCCEEDED", "CANCELLED"}:
                    return run
            rid = run["id"]
            if design_choice is not None:
                self.store.checkpoint(rid, "ui_design/mode", design_choice)
            def stage_boundary_pending():
                if not stop_after:
                    return False
                pending = self.store.get(rid, "replanning/pending", {})
                return (self.store.get(rid, "delivery/journal") or self.store.get(rid, "recovery/active")
                        or (pending and pending.get("stage") not in {"clarify", "provider_research"}))
            blocked_boundary = ("requested_stage_boundary_unavailable" if stop_after == "prototype"
                                else "requested_stage_boundary")
            if stage_boundary_pending():
                # Do not enter downstream work before the bounded stage loop.
                self.store.update(rid, status="PAUSED", pause_reason=blocked_boundary)
                return self.store.run(rid)
            self.store.event(rid, "automation.policy", {"enabled": self.config.load().automation.enabled,
                "count_limits_enforced": False,
                "message": "生成及验收阶段的累计实现、诊断和停滞次数仅供决策参考；旧轮数上限不再触发停止。"})
            if self.store.get(rid, "control/cancel"):
                if coverage_recovery:
                    return self._pause_coverage_rereview(rid, coverage_rereview.Paused(
                        "Cancellation blocks the authorized coverage re-review."))
                self.store.checkpoint(rid, "control/cancel", False)
            self.store.update(rid, status="RUNNING", pause_reason=None, incident_id=None,
                              **({"last_error": None} if run["data"].get("last_error") in {
                                  RecoveryStopped.code, RecoveryPathExhausted.code} else {}))
            from .review_authority import VERSION as authority_version
            self.store.checkpoint(rid, "authority/protocol", authority_version)
            if self.store.get(rid, "replanning/evidence/contracts") is None:
                self._replan_evidence(rid, "contracts", {"coverage": False, "prototype_scope": False, "plan": False})
            owner = asyncio.current_task()
            collector = asyncio.create_task(self._collect_periodically(rid, owner))
            def supervise_monitor(task):
                if not task.cancelled() and task.exception() is not None:
                    owner.cancel()
            collector.add_done_callback(supervise_monitor)
            bridge = None
            if getattr(self, "weixin_notifications", False):
                from .hermes_bridge import supervise
                bridge = asyncio.create_task(supervise(self.project, rid))
            preflight_complete = False
            coverage_scope = coverage_rereview.restrict_controller(coverage_recovery)
            legacy_design_scope = _SAME_PROVIDER_DESIGN_RESUME.set(
                (self, rid, provider, same_provider_revision) if same_provider_revision is not None else None)
            try:
                while True:
                    if stage_boundary_pending():
                        self.store.update(rid, status="PAUSED", pause_reason=blocked_boundary)
                        return self.store.run(rid)
                    try:
                        from .output_limit_recovery import Incident
                        incident = Incident(self.store, rid)
                        if incident.active():
                            incident.reconcile(self.sandbox)
                        if not preflight_complete:
                            await self._storage_boundary(rid, "startup", force=True)
                            report = await self.toolchain.check()
                            self.store.checkpoint(rid, "environment/preflight", report)
                            self.store.event(rid, "environment.preflight_passed", report)
                            preflight_complete = True
                        PlanReviewRecovery(self).reconcile_completion(rid)
                        await self._resume_environment_waits(rid)
                        if self.store.get(rid, "recovery/active"):
                            await self.recovery.resume(rid)
                            if self.store.get(rid, "recovery/active") or self._environment_waits(rid):
                                continue
                        pending = self.store.get(rid, "replanning/pending")
                        if pending:
                            if (pending.get("stage") in {"clarify", "provider_research", "prototype"}
                                    and prototype_admission.selected(self.store, rid)):
                                raise prototype_admission.Blocked("Pending upstream replan conflicts with the admitted prototype")
                            if pending.get("controller_owned"):
                                await self._resume_replan(rid)
                            elif (not await self._refresh_legacy_approval_context(rid)
                                    and not await self._refresh_legacy_build_checks(rid)
                                    and not await self._refresh_legacy_task_checks(rid)):
                                if self.store.get(rid, "plan"):
                                    self._legacy_recovery(rid)
                                    continue
                                await self._resume_replan(rid)
                        return await self._execute(rid, stop_after=stop_after) if stop_after else await self._execute(rid)
                    except prototype_admission.Blocked as exc:
                        return self._pause_prototype_admission(rid, exc)
                    except coverage_rereview.Paused as exc:
                        return self._pause_coverage_rereview(rid, exc)
                    except RecoveryNeeded as exc:
                        if coverage_recovery:
                            return self._pause_coverage_rereview(rid, coverage_rereview.Paused(
                                "Coverage re-review encountered another recovery owner. Its evidence is retained."))
                        if incident.active():
                            return incident.pause("workflow_recovery_requested")
                        self.recovery.submit(rid, exc.failure)
                    except Replan as exc:
                        if (prototype_admission.selected(self.store, rid)
                                and exc.stage in {"clarify", "provider_research", "prototype"}):
                            return self._pause_prototype_admission(rid, exc)
                        if coverage_recovery:
                            return self._pause_coverage_rereview(rid, coverage_rereview.Paused(
                                "Coverage re-review stopped before a competing workflow revision."))
                        if incident.active():
                            return incident.pause("workflow_replan_requested")
                        self._controller_replan(rid, exc)
                    except RecoveryPathExhausted as exc:
                        if coverage_recovery:
                            return self._pause_coverage_rereview(rid, coverage_rereview.Paused(str(exc)))
                        self.store.checkpoint(rid, "recovery/path-exhausted",
                            {"reason": str(exc), "excluded_actions": exc.evidence})
                        self.store.event(rid, "recovery.path_exhausted", {"reason": str(exc)})
                        self.store.update(rid, status="PAUSED", pause_reason=str(exc), last_error=exc.code)
                        return self.store.run(rid)
                    except VisualBriefStale as exc:
                        if coverage_recovery:
                            return self._pause_coverage_rereview(rid, coverage_rereview.Paused(str(exc)))
                        if incident.active():
                            return incident.pause("workflow_visual_authority_changed")
                        # A product answer may arrive while a UI stage is already running.
                        self._controller_replan(rid, Replan("clarify", str(exc)))
                    except HumanIntervention as exc:
                        if (prototype_admission.selected(self.store, rid)
                                and not self.store.get(rid, prototype_admission.PUBLICATION)):
                            return self._pause_prototype_admission(rid, exc)
                        if coverage_recovery:
                            return self._pause_coverage_rereview(rid, coverage_rereview.Paused(exc.requirement.reason))
                        if incident.active():
                            return incident.pause("workflow_human_prerequisite_required")
                        recording = getattr(exc, "acquisition_recording_failure", None)
                        if recording is not None and not recording["audit_recorded"]:
                            raise self._internal_error(rid, exc) from None
                        await self._wait_prerequisite(rid, exc)
                    except (ReviewCompletionStopped, RecoveryStopped):
                        raise
                    except ControllerContractError as exc:
                        raise self._internal_error(rid, exc) from None
                    except Exception as exc:
                        if incident.active():
                            if isinstance(exc, PostCommitError):
                                self.store.event(rid, "output_limit.reconciliation_pending", {"reason": exc.code})
                                self.store.update(rid, status="PAUSED", last_error=exc.code)
                                return self.store.run(rid)
                            return incident.pause("workflow_failure_" + type(exc).__name__)
                        if isinstance(exc, ToolchainUnavailable):
                            self.store.checkpoint(rid, "environment/preflight-failure", exc.report or exc.record())
                        recording = getattr(exc, "acquisition_recording_failure", None)
                        if recording is not None and not recording["audit_recorded"]:
                            # Neither research write established a durable boundary.
                            # Stop this invocation rather than offer a network retry.
                            raise self._internal_error(rid, exc) from None
                        boundary = known_exception(exc, self.store.run(rid)["stage"])
                        if boundary:
                            if (prototype_admission.selected(self.store, rid)
                                    and not self.store.get(rid, prototype_admission.PUBLICATION)):
                                return self._pause_prototype_admission(rid, boundary)
                            if coverage_recovery:
                                return self._pause_coverage_rereview(rid, coverage_rereview.Paused(boundary.requirement.reason))
                            await self._wait_prerequisite(rid, boundary)
                        else:
                            raise self._internal_error(rid, exc) from None
            except RecoveryStopped as exc:
                return self.store.stop_recovery(rid, exc)
            except asyncio.CancelledError:
                if self.store.get(rid, "control/cancel"):
                    journal = self.store.get(rid, "delivery/journal", {})
                    published = journal.get("publication_started", False)
                    if not published:
                        path = self.store.root / "worktrees" / rid
                        hold = self.resources.hold(path, "cancellation archive", rid)
                        self.store.checkpoint(rid, "cancellation/archive_hold", hold)
                    self.store.update(rid, status="PAUSED" if published else "CANCELLED")
                    return self.store.run(rid)
                if collector.done() and not collector.cancelled() and collector.exception() is not None:
                    raise self._internal_error(rid, collector.exception()) from None
                self.store.update(rid, status="PAUSED")
                raise
            except BaseException as exc:
                if isinstance(exc, Exception) and not isinstance(
                        exc, (InternalWorkflowError, HumanIntervention, ReviewCompletionStopped)):
                    exc = self._internal_error(rid, exc)
                try:
                    self.store.update(rid, status="PAUSED", last_error=str(exc)[:2000] if isinstance(exc, InternalWorkflowError)
                                      else type(exc).__name__,
                                      **({"pause_reason": str(exc)} if isinstance(exc, ReviewCompletionStopped) else {}))
                except Exception:
                    pass  # Preserve the original failure when the state store is unavailable.
                raise exc from None
            finally:
                _SAME_PROVIDER_DESIGN_RESUME.reset(legacy_design_scope)
                coverage_rereview.release_controller(coverage_scope)
                if bridge is not None:
                    bridge.cancel()
                    await asyncio.gather(bridge, return_exceptions=True)
                collector.cancel()
                await asyncio.gather(collector, return_exceptions=True)
                errors = []
                try:
                    if self.store.run(rid)["status"] in {"SUCCEEDED", "CANCELLED"}:
                        if self.store.run(rid)["status"] == "CANCELLED":
                            hold = self.store.get(rid, "cancellation/archive_hold")
                            if not hold:
                                hold = self.resources.hold(self.store.root / "worktrees" / rid, "cancellation archive", rid)
                                self.store.checkpoint(rid, "cancellation/archive_hold", hold)
                            self.archive_workspaces(rid)
                            self.resources.release_holds([hold])
                            self.store.checkpoint(rid, "cancellation/archive_hold", None)
                        self.resources.release_run(rid)
                except Exception as exc:
                    errors.append(type(exc).__name__)
                for cleanup in (self.resources.collect, self.resources.collect_artifacts_safely):
                    try:
                        cleanup()
                    except Exception as exc:
                        errors.append(type(exc).__name__)
                if errors:
                    from .progress import safe_event
                    safe_event(self.store, rid, "cleanup.pending", {"errors": errors})

    @staticmethod
    def _environment_boundary(pending):
        try:
            requirement = HumanRequirement.model_validate(pending["requirement"])
            boundary = HumanIntervention(requirement, reason_code=pending["reason_code"], phase=pending["phase"])
            valid = (pending["version"] == 1 and pending["identity"] ==
                     digest([boundary.reason_code, boundary.phase, requirement.model_dump()]) and
                     (requirement.evidence.get("authority") == "external_command_observation"
                      or boundary.reason_code == "prototype_browser_startup_failed"
                      and requirement.evidence.get("authority") == "controller_browser_startup"
                      or boundary.reason_code == "prototype_browser_observation_failed"
                      and requirement.evidence.get("authority") == "controller_browser_observation"))
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise StateConflict("Pending environment observation changed; preserve its original question")
        return boundary

    def _environment_waits(self, rid, *, raw_out=None):
        missing = object()
        raw = self.store.get(rid, "environment/prerequisite-queue", missing)
        pending = {} if raw is missing else raw
        if not isinstance(pending, dict):
            raise StateConflict("Invalid pending environment observations; preserve their original questions")
        for identity, item in pending.items():
            self._environment_boundary(item)
            if identity != item["identity"]:
                raise StateConflict("Pending environment observation identity changed")
        if raw_out is not None:
            from copy import deepcopy
            raw_out.update(present=raw is not missing, value=None if raw is missing else deepcopy(raw))
        return pending

    async def _resume_environment_waits(self, rid):
        # Keep the legacy current pointer/question unchanged, including after a
        # crash between answer persistence and consuming that answer.
        current = self.store.get(rid, "environment/prerequisite-wait")
        if current:
            boundary = self._environment_boundary(current)
            if not self._resume_browser_observation(rid, current, boundary):
                await self._wait_prerequisite(rid, boundary)
        while pending := self._environment_waits(rid):
            active = self.store.get(rid, "recovery/active") or {}
            if active.get("failure", {}).get("evidence", {}).get("resolution_diagnosis"):
                # Validate the entire queue even while its admitted read-only
                # recovery runs. Other prerequisites retain their old semantics.
                return
            await self._wait_prerequisite(rid, self._environment_boundary(next(iter(pending.values()))))

    def _resume_browser_observation(self, rid, current, boundary):
        """A fresh run can reobserve local pages. Never manufacture a prerequisite answer."""
        evidence = boundary.requirement.evidence
        if evidence.get("authority") not in {"controller_browser_startup", "controller_browser_observation"}:
            return False
        key = "prerequisite/" + current["identity"]
        attempt = self.store.get(rid, key, 0)
        question_keys = [f"{key}/{attempt}"]
        questions = self.store.decision_questions(rid, question_keys)
        if any(q["answer"] is not None for q in questions):
            return False
        ref = evidence.get("report")
        if not ref or self.store.get(rid, "prototype_browser_report") != ref:
            raise StateConflict("原型检查的中断记录已发生变化。")
        report = self.artifacts.json(ref)
        if (report.get("failure_kind") not in PROTOTYPE_BROWSER_INTERRUPTED
                or report["failure_kind"] == "browser_cleanup" or not report.get("error")
                or re.search(r"denied|forbidden|EACCES|EPERM|拒绝|权限", report["error"], re.I)):
            return False

        def guard(db, _):
            if (self.store.checkpoint_get_db(db, rid, "environment/prerequisite-wait") != current
                    or self.store.checkpoint_get_db(db, rid, "prototype_browser_report") != ref
                    or self.store.checkpoint_get_db(db, rid, key, 0) != attempt
                    or self.store._decision_questions(db, rid, question_keys) != questions):
                raise StateConflict("原型复查前的中断记录或答复已变化。")
            for q in questions:
                db.execute("UPDATE questions SET superseded=1 WHERE id=? AND answer IS NULL", (q["id"],))
            return {}

        self.store.checkpoints(rid, {"environment/prerequisite-wait": None,
            "recovery/prototype-browser-observation/" + ref["hash"]: ref}, publication=guard)
        return True

    def _pause_coverage_rereview(self, rid, error):
        self.store.update(rid, status="PAUSED", pause_reason=str(error), last_error=error.code)
        return self.store.run(rid)

    def _pause_prototype_admission(self, rid, error):
        self.store.update(rid, status="PAUSED", pause_reason=str(error), last_error=prototype_admission.Blocked.code)
        return self.store.run(rid)

    async def _wait_prerequisite(self, rid, error):
        research = ResearchAcquisitionRecovery(self)
        source_wait = None
        hard = research.hard_error(rid) if error.phase == "provider_research" else None
        if hard is not None:
            error = hard
        elif error.phase == "provider_research" and error.reason_code in {
                "DOCUMENT_ACQUISITION_UNAVAILABLE", "RESEARCH_RESOLVER_UNAVAILABLE",
                "RESEARCH_DESTINATION_REJECTED"}:
            source_wait = research.waiting(rid)
            if source_wait is not None:
                error = research.wait_error(source_wait)
        requirement = error.requirement.model_dump()
        identity = digest([error.reason_code, error.phase, requirement])
        # Keep the exact observation until the responsible recovery path resolves it.
        command_failure = error.requirement.evidence.get("authority") == "external_command_observation"
        observed_environment = command_failure or (error.reason_code == "prototype_browser_startup_failed"
            and error.requirement.evidence.get("authority") == "controller_browser_startup") or (
            error.reason_code == "prototype_browser_observation_failed"
            and error.requirement.evidence.get("authority") == "controller_browser_observation")
        wait_key = "environment/prerequisite-wait"
        if observed_environment:
            pending = {"version": 1, "identity": identity, "reason_code": error.reason_code,
                       "phase": error.phase, "requirement": requirement}
            if command_failure:
                from .resolution_diagnosis import admit
                if admit(self, rid, pending):
                    return
            previous = self.store.get(rid, wait_key)
            if previous and previous != pending:
                raise StateConflict("Another environment observation is awaiting its original answer")
            self.store.checkpoint(rid, wait_key, pending)
        self.store.record_fault(rid, {"route": "human", "reason_code": error.reason_code,
                                     "phase": error.phase, "human_requirement": requirement})
        key = "prerequisite/" + identity
        attempt = self.store.get(rid, key, 0)
        interaction = choice_spec(["已处理，重新核对", "暂停，稍后续跑"], ["retry", "pause"], yes_no=True)
        interaction["pause_on"] = "n"
        question_key = f"{key}/{attempt}"
        prompt = error.requirement.prompt()
        from .recovery_notices import external_retry, prerequisite_reason
        from .review_materials import ReviewMaterialChanged
        from .skill_candidates import ANCHOR_MODE_MISMATCH, INITIALIZATION_UNKNOWN
        retained = self.store.decision_questions(rid, [question_key])
        prior = next((q for q in retained if q["artifact_hash"] == identity), None)
        outage = external_retry(error)
        preparation_question = None
        if command_failure:
            from .candidate_environment_prerequisite import bind_question
            preparation_question = bind_question(self, rid, pending, question_key, prompt, interaction)
        if prior and prior["answer"] is not None:
            original = self.store.question(prior["id"])
            prompt, interaction = original["prompt"], original["interaction"]
        elif outage and not source_wait:
            prompt = outage
            interaction = external_retry_choices()
        else:
            reason = prerequisite_reason(error, artifacts=getattr(self, "artifacts", None), rid=rid)
            # Offline recovery commands bind the unanswered record to the original
            # evidence. Keep that handle without entering WAITING_USER or dispatching.
            if (command_failure or source_wait or isinstance(error, ReviewMaterialChanged)
                    or error.reason_code == "prototype_evidence_capability_unavailable"
                    or error.requirement.reason in {ANCHOR_MODE_MISMATCH, INITIALIZATION_UNKNOWN}):
                handle = prior or self.store.request(rid, question_key, question_text(prompt), identity, interaction)
                reason += f"\n已保留原始前提记录 {handle['id']}，供对应的恢复流程核对。"
                retained = []
            raise RecoveryStopped(reason, reason_code=error.reason_code,
                evidence_refs=error.requirement.evidence_refs, retire=[q["id"] for q in retained])
        answer_receipt = {}
        if preparation_question is None:
            await self._ask(rid, question_key, prompt, identity, interaction)
        else:
            await self._ask(rid, question_key, prompt, identity, interaction, _receipt_out=answer_receipt)
        if source_wait is not None:
            questions = self.store.decision_questions(rid, [f"{key}/{attempt}"])
            matching = [question for question in questions
                        if question["artifact_hash"] == identity and question["answer"] is not None]
            if len(matching) != 1:
                raise StateConflict("Research prerequisite lost its exact submitted answer")
            research.consume_wait(rid, source_wait, matching[0]["id"])
            return
        updates = {key: attempt + 1}
        if isinstance(error, ReviewMaterialChanged):
            failure = error.requirement.evidence.get("review_material_failure", {})
            failed_key, expected = failure.get("key"), failure.get("state")
            if (not isinstance(failed_key, str) or not failed_key.startswith("infra/")
                    or not isinstance(expected, dict) or expected.get("pending") is not False
                    or expected.get("error_kind") != "review_material_changed"
                    or not expected.get("error_input") or self.store.get(rid, failed_key) != expected):
                raise StateConflict("Review material recovery lost its exact failed invocation")
            # The original prerequisite answer permits one fresh recheck of these
            # repaired inputs, not acceptance, another provider or a budget reset.
            granted = {**expected, "grant": expected["grant"] + 1}
            granted.pop("error_input")
            updates[failed_key] = granted
        if observed_environment:
            queue_before = {}
            queued = (self._environment_waits(rid, raw_out=queue_before) if preparation_question is not None
                      else self._environment_waits(rid))
            if identity in queued and queued[identity] != pending:
                raise StateConflict("Queued environment observation no longer matches its original answer")
            queued.pop(identity, None)
            updates.update({wait_key: None, "environment/prerequisite-queue": queued})
        publication = None
        if preparation_question is not None:
            from .candidate_environment_prerequisite import answer_publication
            publication = answer_publication(self, rid, pending, preparation_question,
                answer_receipt.get('question'), queue_before, updates)
        if publication is None:
            self.store.checkpoints(rid, updates)
        else:
            self.store.checkpoints(rid, updates, publication=publication)

    def _internal_error(self, rid, error):
        import traceback
        incident = identifier("incident")
        # Exception text and locals may contain native configuration or credentials.
        frames = [{"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                  for frame in traceback.extract_tb(error.__traceback__)]
        record = {"route": "internal_error", "reason_code": "unclassified_exception", "incident_id": incident,
                  "exception_type": type(error).__name__, "frames": frames}
        reason = None
        if isinstance(error, ControllerContractError):
            reason = str(error)
            record.update(reason_code=error.reason_code, reason=reason)
        recording = getattr(error, "acquisition_recording_failure", None)
        if recording is not None:
            record["research_recording_failure"] = recording
        try:
            record["phase"] = self.store.run(rid)["stage"]
            self.store.record_fault(rid, record, pause=True)
        except Exception:
            return InternalWorkflowError(incident, type(error).__name__, saved=False, reason=reason)
        return InternalWorkflowError(incident, type(error).__name__, reason=reason)

    def _replan_evidence(self, rid, scope, criteria, **identity):
        self.store.checkpoint(rid, f"replanning/evidence/{scope}", {"criteria": criteria, **identity})

    def _controller_replan(self, rid, exc):
        plan = self.store.get(rid, "plan")
        if exc.stage == "plan" and plan:
            key = "recovery/controller-contract/" + digest([plan, exc.reason])
            self.store.checkpoint(rid, key, {"stage": exc.stage, "reason": exc.reason})
            correction = self.store.get(rid, "authority/correction", {}) or {}
            self.recovery.submit(rid, FailureRecord.create(kind="contract", component="controller", origin_id="plan",
                step="contract", obligations=sorted({r for t in plan["tasks"] for r in t["requirement_ids"]}),
                evidence_refs=[key, "plan"], evidence={"reason": exc.reason,
                    **({"authority_correction": correction} if correction.get("reason") == exc.reason else {})}))
        elif exc.design_rejection is not None:
            from .design_rejection import bind_pending

            self.store.prepare_replan(rid, exc.stage, exc.reason,
                owner=lambda db, pending: bind_pending(self, rid, db, pending, exc.design_rejection))
        elif exc.study_rejection is not None:
            if exc.stage != "prototype":
                raise StateConflict("Design study rejection belongs to the prototype stage")
            self.store.prepare_replan(rid, exc.stage, exc.reason, owner=lambda db, pending: {
                **pending, "controller_owned": True, "supersede_keys": exc.supersede_keys,
                "study_rejection": exc.study_rejection})
        elif exc.prototype_failure is not None:
            from .prototype_recovery import PENDING

            def bind_prototype_failure(db, pending):
                phase = self.store.checkpoint_get_db(db, rid, PENDING) or {}
                if (exc.stage != "prototype" or digest(phase.get("candidate")) != exc.prototype_failure["candidate"]
                        or digest(phase.get("document")) != exc.prototype_failure["document"]):
                    raise StateConflict("Prototype changed before journaling its gate failure")
                return {**pending, "controller_owned": True, "supersede_keys": exc.supersede_keys,
                        "prototype_failure": exc.prototype_failure}

            self.store.prepare_replan(rid, exc.stage, exc.reason, owner=bind_prototype_failure, diagnostic=exc.diagnostic)
        else:
            pending = self.store.prepare_replan(rid, exc.stage, exc.reason, diagnostic=exc.diagnostic, repair_review=exc.repair_review)
            self.store.checkpoint(rid, "replanning/pending", {**pending, "controller_owned": True,
                "supersede_keys": exc.supersede_keys})

    def _replan_contract(self, rid, name, valid):
        saved = self.store.get(rid, "replanning/evidence/contracts", {})
        criteria = {"coverage": False, "prototype_scope": False, "plan": False, **saved.get("criteria", {})}
        criteria[name] = valid
        self._replan_evidence(rid, "contracts", criteria)

    def _coverage_replan(self, rid, context, assessment, question_key, fingerprint, reason):
        """Missing internal evidence is a controller correction, not a user prerequisite."""
        questions = [q for q in self.store.decision_questions(rid, [question_key])
                     if q["artifact_hash"] == fingerprint]
        answered = [q for q in questions if q["answer"] is not None]
        if answered:
            context = {**context, "additional_evidence": self.store.question(answered[-1]["id"])["answer"]}
        self.store.checkpoints(rid, {
            "clarify_context": {**context, "controller_feedback": reason},
            "recovery/coverage-contract/" + digest(assessment): assessment,
        })
        raise Replan("clarify", reason, supersede_keys=[question_key] if questions and not answered else [])

    def _replan_checks(self, rid, scope, commands, results, work, environment, *, defer_task_states=False):
        source = tree_hash(work)
        from .clause_migration import schedule
        scoped = bool(schedule(self.store, rid, self.store.get(rid, "clarify") or {}))
        updates = IssueLedger(self.store, self.artifacts).check_updates(
            rid, scope.removeprefix("task/"), commands, results, work, environment)
        updates[f"replanning/evidence/{scope}"] = {
            "criteria": check_criteria(commands, results, source, environment.fingerprint, distinguish_unobserved=scoped),
            "progress_criteria": check_criteria(commands, results, source, environment.fingerprint, process_exit=True,
                                             distinguish_unobserved=scoped),
            "source_hash": source, "environment_hash": environment.fingerprint,
            "comparable": all(row["valid"] for row in updates["recovery/observations/" + scope.removeprefix("task/")])}
        if scope.startswith("task/"):
            origin = scope.removeprefix("task/")
            for task in self.store.get(rid, "plan", {}).get("tasks", []):
                if (task.get("origin_id") or task["id"]) == origin:
                    key = "task_state/" + task["id"]
                    state = self.store.get(rid, key, {"version": 1, "revision": 1, "implementation": "pending"})
                    observed = updates["recovery/observations/" + origin]
                    verdict = ("valid" if observed and all(r["passed"] for r in observed) else
                               "failed" if any(r["valid"] and not r["passed"] for r in observed) else "stale")
                    updates[key] = {**state, "evidence": verdict}
        elif scope == "final-checks" and updates[f"replanning/evidence/{scope}"]["comparable"]:
            plan_data = self.store.get(rid, "plan")
            if plan_data:
                plan = parse_plan(plan_data)
                done = set(self.store.get(rid, "develop/done", []))
                for task in plan.tasks:
                    if task.id not in done:
                        continue
                    required = verification_commands(task.checks, work, plan.runtime_prepare)
                    identities = {(tuple(c.argv), c.cwd) for c in required}
                    selected = [c for c in commands if (tuple(c.argv), c.cwd) in identities]
                    rows = [r for r in results if (tuple(r.argv), r.cwd) in identities]
                    if identities != {(tuple(r.argv), r.cwd) for r in rows}:
                        continue
                    updates.update(IssueLedger(self.store, self.artifacts).check_updates(
                        rid, task.origin_id or task.id, selected, rows, work, environment, previous=updates["issues"]))
                    key = "task_state/" + task.id
                    state = self.store.get(rid, key, {"version": 1, "revision": 1, "implementation": "accepted"})
                    observed = updates["recovery/observations/" + (task.origin_id or task.id)]
                    updates[key] = {**state, "evidence": "valid" if all(r["passed"] for r in observed) else "failed"}
        if defer_task_states:
            updates = {key: value for key, value in updates.items() if not key.startswith("task_state/")}
        self.store.checkpoints(rid, updates)
        owner = "final" if scope == "final-checks" else scope.removeprefix("task/")
        summaries = updates["recovery/observations/" + scope.removeprefix("task/")]
        proof = {"checkpoint": f"replanning/evidence/{scope}", "source_hash": source,
                 "environment_hash": environment.fingerprint}
        if commands and summaries and all(row["valid"] for row in summaries):
            self.convergence.milestone(rid, owner, "checks_valid", proof)
        producers = [c for c in commands if c.outputs]
        if producers and all(any(row["cwd"] == c.cwd and row["argv"] == c.argv and row["valid"]
                and row["passed"] for row in summaries) for c in producers):
            self.convergence.milestone(rid, owner, "build_ready", proof)
        self.store.event(rid, "recovery.observed", {"scope": scope,
            "checks": updates["recovery/observations/" + scope.removeprefix("task/")]})

    @staticmethod
    def _upstream_replan_failure(pending, evidence=None):
        return FailureRecord.create(kind="contract", component="controller", origin_id="gates",
            step="upstream", obligations=["accepted_requirements"], evidence_refs=["replanning/pending"],
            evidence={"pending": pending, "checks": pending.get("verification_recheck", {}).get("checks", []),
                      **(evidence or {})})

    async def _grant_replan(self, rid, pending):
        from .design_rejection import CorrectedDesignRejection, DesignRejection

        publication = None
        if pending.get("prototype_failure"):
            from .prototype_recovery import PENDING, require_observation
            phase = self.store.get(rid, PENDING, {})
            specification = self.store.get(rid, "clarify", {})
            require_observation(self, rid, pending, phase, specification)

            def publication(db, *_):
                get = self.store.checkpoint_get_db
                if get(db, rid, PENDING) != phase or get(db, rid, "clarify") != specification:
                    raise StateConflict("Prototype recovery inputs changed before authorization")
                require_observation(self, rid, pending, phase, specification)
                return {}

        corrected = CorrectedDesignRejection.load(self, rid, pending)
        if corrected is not None:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                return self.recovery_policy.corrected_design_reset(corrected, db, pending, reserve=True)

        work = self.store.root / "worktrees" / rid / "integration"
        if not work.is_dir():
            work = self.project
        review_evidence = PlanReviewRecovery(self).evidence(rid, pending, work)
        rejection = DesignRejection.load(self, rid, pending, work)
        if rejection is not None and (review_evidence or self.store.get(rid, "plan")):
            raise StateConflict("Architecture rejection requires its original stage owner")
        # A controller-owned correction or an authorized local patch has already
        # been adjudicated. Counts do not introduce an extra approval boundary.
        key = f"replan-stalled/{pending['evaluation']}"
        answered = [q for q in self.store.decision_questions(rid, [key]) if q["answer"] is not None]
        if answered and not pending.get("granted") and not review_evidence and rejection is None:
            question = self.store.question(answered[-1]["id"])
            await self._ask(rid, key, question["prompt"], question["artifact_hash"], question["interaction"])
            PlanReviewRecovery(self).evidence(rid, pending, work)
            pending = {**pending, "granted": True, "authority_sources": self.authority.identity(rid)}
            self.store.checkpoint(rid, "replanning/pending", pending)
        if pending.get("granted"):
            permit = pending.get("correction_permit") or pending.get("permit")
            if rejection is not None:
                with self.store.connect() as db:
                    db.execute("BEGIN")
                    rejection.consumption(db, pending, permit)
            if review_evidence and not permit:
                raise StateConflict("Upstream plan review requires a new permit for its evidenced owner")
            if (not permit and self.store.get(rid, "authority/protocol")
                    and pending.get("authority_sources") != self.authority.identity(rid)):
                raise StateConflict("Stage return authorization needs current source reassessment")
            self.recovery_policy.validate_consumption(rid, permit,
                expected={"plan_patch" if pending["stage"] == "plan" else pending["stage"]})
            correction = self.store.get(rid, "authority/correction", {}) or {}
            if correction and not correction.get("completed"):
                self.authority.correction_evidence(rid, pending, correction)
            return pending
        active = self.store.get(rid, "recovery/active", {}) or {}
        if active.get("permit") and active.get("decision", {}).get("action") == "plan_patch":
            if review_evidence:
                raise StateConflict("Upstream plan review needs its own authorization, not an active plan-patch permit")
            return pending
        from .recovery import RecoveryDecision
        stage = "plan_patch" if pending["stage"] == "plan" else pending["stage"]
        correction = self.store.get(rid, "authority/correction", {}) or {}
        authority_evidence = self.authority.correction_evidence(rid, pending, correction)
        from .plan_repair_progress import evaluate as evaluate_plan_repair

        plan_repair = (evaluate_plan_repair(self, rid, pending, correction)
                       if not review_evidence and rejection is None else None)
        failure = self._upstream_replan_failure(pending, {**authority_evidence, **review_evidence,
            **({"review": rejection.phase["review"]} if rejection is not None else {})})
        action = RecoveryDecision(failure_id=failure.id, action=stage, budget_owner="gates",
                                  reason=pending["reason"], evidence_refs=failure.evidence_refs)
        work = self.store.root / "worktrees" / rid / "integration"
        if not work.is_dir():
            work = self.project
        proposed = {"attempt": pending["evaluation"], "failure": failure.model_dump()}
        _, permit = await self.recovery_policy.authorize(rid, failure, proposed, work, None, action,
            operation="controller-replan", established=bool(plan_repair or pending["decision"].get("improved", False)),
            candidates={stage: action}, controller_owned=True, supersede_keys=pending.get("supersede_keys", []),
            compare_reentry_reason=bool(pending.get("controller_owned") and not review_evidence
                                        and rejection is None and not plan_repair),
            **({"publication": publication} if publication is not None else {}),
            **({"design_rejection": rejection} if rejection is not None else {}))
        PlanReviewRecovery(self).evidence(rid, pending, work)
        if rejection is not None:
            with self.store.connect() as db:
                db.execute("BEGIN")
                rejection.consumption(db, pending, permit)
        self.recovery_policy.start(rid, permit)
        pending = {**pending, "granted": True, "permit": permit}
        self.store.checkpoint(rid, "replanning/pending", pending)
        return pending

    async def _resume_replan(self, rid):
        from .design_rejection import CorrectedDesignRejection, DesignRejection
        from .prototype_recheck import recover_missing_headless_shell, recover_missing_page_scope

        pending = self.store.get(rid, "replanning/pending")
        work = self.store.root / "worktrees" / rid / "integration"
        if not work.is_dir():
            work = self.project
        if recover_missing_page_scope(self, rid, pending, work):
            return
        if await recover_missing_headless_shell(self, rid, pending, work):
            return
        pending = await self._grant_replan(rid, pending)
        pending = prepare_reentry(self.store, rid, pending, work)
        corrected = CorrectedDesignRejection.load(self, rid, pending)
        if corrected is not None:
            self.store.complete_replan(rid, STAGES[STAGES.index("design"):], [], complete_permit=True,
                check_owner=lambda db, saved: self.recovery_policy.corrected_design_reset(corrected, db, saved),
                preserve=corrected.preserve, record_reset=corrected.record_reset)
            return
        rejection = DesignRejection.load(self, rid, pending, work)
        # Include already archived refs when recovering an interruption mid-archive.
        archived = self.archive_workers(rid, pending["generation"])
        self.store.supersede_questions(rid, f"replan-stalled/{pending['evaluation']}")
        plan_completion = PlanReviewRecovery(self).prepare_completion(rid, pending, work, archived)
        atomic_permit = ResearchAcquisitionRecovery(self).active(rid) if pending["stage"] == "provider_research" else None
        self.store.complete_replan(rid, STAGES[STAGES.index(pending["stage"]):], archived,
                                   **({"complete_permit": True} if atomic_permit or rejection is not None else {}),
                                   **({"check_owner": lambda db, saved: rejection.consumption(db, saved, saved.get("permit"))}
                                      if rejection is not None else {}),
                                   **({"plan_review_completion": plan_completion} if plan_completion is not None else {}))
        self.recovery_policy.complete(rid, pending.get("permit"), {"status": "gate_reset", "stage": pending["stage"]})

    def _legacy_recovery(self, rid):
        pending = self.store.get(rid, "replanning/pending")
        plan = parse_plan(self.store.get(rid, "plan"))
        for task in plan.tasks:
            key = "develop/task/" + task.id
            proposal = self.store.get(rid, "invocation/" + key, {}).get("result", {})
            if proposal.get("replan_stage") == pending["stage"] and proposal.get("replan_reason") == pending["reason"]:
                saved = self.store.get(rid, key, {})
                work = self.store.root / "worktrees" / rid / f"{task.id}-p{pending['generation']}"
                checks = pending.get("verification_recheck", {}).get("checks", saved.get("feedback", {}).get("checks", []))
                source = tree_hash(work) if work.is_dir() else None
                identity = {"source_hash": source} if checks and all(c.get("source_hash") == source for c in checks) else {}
                self.store.checkpoint(rid, key, {**saved, **identity, "workspace": saved.get("workspace", str(work))})
                failure = FailureRecord.create(kind="proposal", component="legacy_adapter", task_id=task.id,
                    origin_id=task.origin_id or task.id, step="task", obligations=task.requirement_ids,
                    evidence_refs=["replanning/pending", key, "invocation/" + key],
                    evidence={"pending": pending, "task": saved,
                              "checks": pending.get("verification_recheck", {}).get("checks", saved.get("feedback", {}).get("checks", []))},
                    proposal=proposal)
                self.recovery.submit(rid, failure)
                return
        self.recovery.submit(rid, FailureRecord.create(kind="contract", component="legacy_adapter", origin_id="plan",
            step="contract", obligations=[r for t in plan.tasks for r in t.requirement_ids],
            evidence_refs=["replanning/pending"], evidence={"pending": pending}))

    async def _refresh_legacy_task_checks(self, rid):
        """Recheck a pending task whose old checker failed to collect test evidence.

        Only an unchanged candidate and a replan bound to that task's exact saved
        response qualify. Fresh checks replace feedback, never independent review.
        """
        pending = self.store.get(rid, "replanning/pending", {})
        plan_data = self.store.get(rid, "plan")
        if pending.get("stage") != "plan" or not plan_data:
            return False
        plan = parse_plan(plan_data)
        for task in plan.tasks:
            key = f"develop/task/{task.id}"
            saved = self.store.get(rid, key, {})
            invocation = self.store.get(rid, "invocation/" + key, {})
            proposal = invocation.get("result", {})
            if (saved.get("phase") != "implementing" or saved.get("implementation")
                    or proposal.get("replan_stage") != "plan" or proposal.get("changes")
                    or proposal.get("replan_reason") != pending["reason"]):
                continue
            previous = [CheckResult.model_validate(row) for row in saved.get("feedback", {}).get("checks", [])]
            work = self.store.root / "worktrees" / rid / f"{task.id}-p{pending['generation']}"
            if not work.is_dir() or work.is_symlink() or not previous:
                continue
            source = tree_hash(work)
            if any(row.source_hash != source for row in previous):
                continue
            affected = any(row.checker_version in {"verification-v2", "verification-v3"} and row.tests == 0
                           and (not row.report or row.report_status in {"missing", "invalid"})
                           and test_runner(row.argv, work if row.cwd == "." else work / row.cwd)
                           and any(row.command_hash in command_hashes(command) for command in task.checks)
                           for row in previous)
            if not affected:
                continue
            recovery_key = f"candidate/verification-recovery/{task.id}/p{pending['generation']}"
            record = {"pending": pending, "task": saved, "invocation": invocation,
                      "workspace": str(work), "checker_version": CHECKER_VERSION}
            self.store.checkpoint(rid, recovery_key, record)
            with observe_activity(self.store, rid, f"重新采集检查证据（{task.id}）") as activity:
                environment = await self._environment(work, rid, plan)
                checks = await self._run_checks(rid, task.checks, work, environment)
                activity.finish("verified" if passed(checks) else "unpassed")
            record["checks"] = [row.model_dump() for row in checks]
            record["environment"] = {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
                "resolution": environment.resolution, "candidate_source": environment.candidate_source}
            self.store.checkpoint(rid, recovery_key, record)
            self._replan_checks(rid, f"task/{task.origin_id or task.id}", task.checks, checks, work, environment)
            if not reusable(task.checks, checks, work, environment, self.artifacts).allowed or tree_hash(work) != source:
                self.store.checkpoint(rid, "replanning/pending", {**pending, "verification_recheck": {
                    "checks": record["checks"], "recovery_key": recovery_key, "checker_version": CHECKER_VERSION}})
                return False
            updated = {**saved, "feedback": {**saved.get("feedback", {}), "checks": record["checks"],
                       "controller_recheck": {"previous_request": proposal, "checker_version": CHECKER_VERSION}}}
            self.store.recover_verification_replan(rid, pending, key, saved, updated, recovery_key, record)
            self._replan_checks(rid, f"task/{task.origin_id or task.id}", task.checks, checks, work, environment)
            return True
        return False

    async def _refresh_legacy_build_checks(self, rid):
        """Recheck a retained candidate with missing build prerequisites, once.

        Bind recovery to the exact old task proposal and unchanged source. All
        original checks still run; a build alone cannot cancel a pending rollback.
        """
        pending = self.store.get(rid, "replanning/pending", {})
        plan_data = self.store.get(rid, "plan")
        if pending.get("stage") != "plan" or not plan_data:
            return False
        plan = parse_plan(plan_data)
        for task in plan.tasks:
            key = f"develop/task/{task.id}"
            saved = self.store.get(rid, key, {})
            invocation = self.store.get(rid, "invocation/" + key, {})
            proposal = invocation.get("result", {})
            if (saved.get("phase") != "implementing" or saved.get("implementation") or saved.get("patch")
                    or "verification_contract_version" in saved
                    or proposal.get("replan_stage") != "plan"
                    or proposal.get("replan_reason") != pending["reason"]):
                continue
            work = self.store.root / "worktrees" / rid / f"{task.id}-p{pending['generation']}"
            previous = [CheckResult.model_validate(c) for c in saved.get("feedback", {}).get("checks", [])]
            if not work.is_dir() or work.is_symlink() or not previous:
                continue
            source = tree_hash(work)
            if any(c.source_hash != source for c in previous):
                continue
            commands = verification_commands(task.checks, work, plan.runtime_prepare)
            inserted = [c for c in commands if c.outputs and not any(
                c.argv == original.argv and c.cwd == original.cwd for original in task.checks)]
            affected = any(c.checker_version in {"verification-v2", "verification-v3", "verification-v4"}
                           and c.exit_code and any(c.command_hash in command_hashes(original) for original in task.checks)
                           for c in previous)
            if not inserted or not affected:
                continue
            recovery_key = f"candidate/build-recovery/{task.id}/p{pending['generation']}"
            record = {"pending": pending, "task": saved, "invocation": invocation,
                      "workspace": str(work), "source_hash": source,
                      "verification_contract": self._verification_contract(commands)}
            with self.store.connect() as db:
                original_wires = {name: self.store.checkpoint_wire_bytes_db(db, rid, slot)
                    for name, slot in (("task", key), ("invocation", "invocation/" + key))}
            record.update(binding={"task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
                                   "authority": self.authority.identity(rid)},
                original_wires={name: self.artifacts.put(wire, "legacy_operation_wire")
                                for name, wire in original_wires.items()})
            guards = {"plan": plan_data, "invocation/" + key: invocation,
                "rounds/" + (task.origin_id or task.id): self.store.get(rid, "rounds/" + (task.origin_id or task.id))}
            questions = self.store.decision_questions(rid, [f"replan-stalled/{pending['evaluation']}"])
            if any(row["answer"] is not None for row in questions):
                return False  # Let the original answered request follow its normal owner.
            record["publication_guard"] = {"checkpoints": guards, "questions": questions}
            self.store.checkpoint(rid, recovery_key, record)
            with observe_activity(self.store, rid, f"补齐构建前置并复测（{task.id}）") as activity:
                environment = await self._environment(work, rid, plan)
                checks = await self._run_checks(rid, commands, work, environment)
                activity.finish("verified" if passed(checks) else "unpassed")
            record["checks"] = [c.model_dump() for c in checks]
            self.store.checkpoint(rid, recovery_key, record)
            self._replan_checks(rid, f"task/{task.origin_id or task.id}", commands, checks, work, environment)
            if tree_hash(work) != source or not reusable(commands, checks, work, environment, self.artifacts).allowed:
                self.store.observe_task_replan(rid, pending, key, saved, {
                    "checks": record["checks"], "recovery_key": recovery_key, "checker_version": CHECKER_VERSION,
                    "verification_contract": record["verification_contract"]}, guards=guards,
                    authority_sources=record["binding"]["authority"], questions=questions)
                return False
            from .legacy_source import clean_reassessment_scene
            record["reassessment_source"] = clean_reassessment_scene(
                self, work, git(work, "rev-parse", "HEAD"), commands, record["checks"])
            updated = {**saved, "verification_contract_version": BUILD_CONTRACT_VERSION,
                       "feedback": {**saved.get("feedback", {}), "checks": record["checks"],
                           "controller_recheck": {"previous_request": proposal, "checker_version": CHECKER_VERSION,
                                                  "verification_contract": record["verification_contract"]}}}
            self.store.recover_task_replan(rid, pending, key, saved, updated, recovery_key, record, "build.recovered",
                guards=guards, authority_sources=record["binding"]["authority"], questions=questions)
            self._replan_checks(rid, f"task/{task.origin_id or task.id}", commands, checks, work, environment)
            return True
        return False

    @staticmethod
    def _verification_contract(commands):
        return ExecutionContract(commands=commands).model_dump()

    def _preparation_failure(self, rid, commands, work, exc, task=None):
        key = "recovery/preparation/" + digest([task.origin_id or task.id if task else "final", str(work), [c.model_dump() for c in commands], str(exc)])
        evidence = {"commands": [c.model_dump() for c in commands], "error": str(exc), "source_hash": tree_hash(work)}
        if task:
            from .task_feedback import failure_input
            evidence.update(failure_input(self, rid, task, self.store.get(rid, "develop/task/" + task.id, {})))
        self.store.checkpoint(rid, key, evidence)
        return RecoveryNeeded(FailureRecord.create(kind="contract", component="verification_preparation",
            origin_id=task.origin_id or task.id if task else "final", task_id=task.id if task else "", step="checks",
            obligations=task.requirement_ids if task else [digest([c.cwd, c.argv]) for c in commands],
            evidence_refs=[key], evidence=evidence))

    def _task_commands(self, rid, task, work, plan):
        try:
            return verification_commands(task.checks, work, plan.runtime_prepare)
        except VerificationPreparationError as exc:
            raise self._preparation_failure(rid, task.checks, work, exc, task) from exc

    def _verification_operation(self, rid, commands, work, environment, task=None, *, phase="final", operation=None):
        if phase == "runtime" and operation:
            return digest([rid, phase, operation])
        saved = self.store.get(rid, "develop/task/" + task.id, {}) if task else {}
        permit = saved.get("recovery_permit") if task else self.store.get(rid, "recovery/final-action")
        return digest([rid, phase, str(work), tree_hash(work), environment.fingerprint if environment else "host",
                       [c.model_dump() for c in commands], CHECKER_VERSION, permit, saved.get("observation_id"), operation])

    async def _run_checks(self, rid, commands, work, environment):
        # The whole verifier batch is one natural boundary; active commands keep
        # their existing timeout, cancellation and evidence-collection contract.
        self._active_check_batches += 1
        try:
            await self._storage_boundary(rid, "verification", force=True)
            from .delivery_design_reentry import require_task_inspection_dispatch
            require_task_inspection_dispatch()
            from .candidate_workspace import current_execution
            binding = current_execution()
            if binding is not None:
                if Path(binding.candidate.source) != work or binding.commands != [c.model_dump() for c in commands]:
                    raise StateConflict("Check consumer differs from the candidate execution binding")
                return await self.verifier.run_candidate(binding, environment)
            return await self.verifier.run(commands, work, environment)
        finally:
            self._active_check_batches -= 1

    async def _checks(self, rid, commands, work, environment, task=None, *, phase="final", operation=None, review_owner=None):
        identity = self._verification_operation(rid, commands, work, environment, task, phase=phase, operation=operation)
        token = verification_operation.set(identity)
        consumer_token = review_consumer.set(review_owner if review_owner is not None else consumer_key(task, phase))
        try:
            return await self._run_checks(rid, commands, work, environment)
        except VerificationRefreshNeeded as exc:
            evidence = {"commands": [c.model_dump() for c in commands], "checks": exc.checks,
                "execution_interrupted": exc.reason_code == "execution_interrupted", "verification_assessment": {
                    "allowed": False, "issues": [{"code": exc.reason_code, "category": "evidence"}]}}
            if phase in {"runtime", "reintegration"}:
                raise RuntimeVerificationError(evidence) from exc
            if task:
                from .task_feedback import failure_input
                evidence.update(failure_input(self, rid, task, self.store.get(rid, "develop/task/" + task.id, {})))
            raise RecoveryNeeded(FailureRecord.create(kind="evidence", component="verification",
                origin_id=(task.origin_id or task.id) if task else "final", task_id=task.id if task else "",
                step=exc.reason_code, phase="task" if task else phase,
                obligations=task.requirement_ids if task else [digest(c.model_dump()) for c in commands],
                evidence_refs=["verification/batches/" + identity],
                evidence=evidence)) from exc
        except VerificationPreparationError as exc:
            if phase in {"runtime", "reintegration"}:
                raise RuntimeVerificationError({"commands": [c.model_dump() for c in commands], "checks": [],
                    "verification_error": "verification contract unavailable", "verification_assessment": {
                        "allowed": False, "issues": [{"code": "contract_unavailable", "category": "contract"}]}}) from exc
            raise self._preparation_failure(rid, commands, work, exc, task) from exc
        finally:
            verification_operation.reset(token)
            review_consumer.reset(consumer_token)

    async def _refresh_legacy_approval_context(self, rid):
        """Let an old, unapplied task reassess its exact replan with proven consent.

        An actual human decision for the unchanged prototype is mandatory. Only
        requests made before approval receipts were supplied qualify, once.
        """
        pending = self.store.get(rid, "replanning/pending", {})
        plan_data, prototype = self.store.get(rid, "plan"), self.store.get(rid, "prototype")
        if pending.get("stage") != "prototype" or not plan_data or not prototype:
            return False
        actions = prototype.get("browser_actions", [])
        integration = self.store.root / "worktrees" / rid / "integration"
        if (not integration.is_dir() or integration.is_symlink()
                or not self.approvals.human(rid, integration, actions)):
            return False
        for task in parse_plan(plan_data).tasks:
            key = f"develop/task/{task.id}"
            saved = self.store.get(rid, key, {})
            invocation = self.store.get(rid, "invocation/" + key, {})
            proposal = invocation.get("result", {})
            if (saved.get("phase") != "implementing" or saved.get("implementation") or saved.get("patch")
                    or "approval_context_version" in saved
                    or proposal.get("replan_stage") != "prototype" or proposal.get("changes")
                    or proposal.get("replan_reason") != pending["reason"]):
                continue
            work = self.store.root / "worktrees" / rid / f"{task.id}-p{pending['generation']}"
            if (not work.is_dir() or work.is_symlink()
                    or prototype_identity(work, actions) != prototype_identity(integration, actions)):
                continue
            source = tree_hash(work)
            recovery_key = f"candidate/approval-recovery/{task.id}/p{pending['generation']}"
            record = {"pending": pending, "task": saved, "invocation": invocation,
                      "workspace": str(work), "source_hash": source, "context_version": APPROVAL_CONTEXT_VERSION}
            self.store.checkpoint(rid, recovery_key, record)
            try:
                with observe_activity(self.store, rid, f"核验历史原型审批（{task.id}）"):
                    receipt = await self._ensure_prototype_approval(rid, integration, prototype)
            except Replan as exc:
                # A pending rollback cannot be replaced by raising another Replan.
                # Preserve it and expose the real failed gate without a busy loop.
                raise ApprovalBoundary(f"历史原型审批复核未通过：{exc.reason}") from exc
            if (tree_hash(work) != source or not self.approvals.current(rid, work, actions, self.browser_check_version())):
                raise StateConflict("审批恢复期间候选发生变化，已保留回退现场")
            record["approval"] = receipt
            updated = {**saved, "approval_context_version": APPROVAL_CONTEXT_VERSION,
                       "feedback": {**saved.get("feedback", {}), "controller_approval_recheck": {
                           "previous_request": proposal, "prototype_approval": receipt}}}
            self.store.recover_task_replan(rid, pending, key, saved, updated, recovery_key, record, "approval.recovered")
            return True
        return False

    async def _storage_observation(self, rid, *, force=False, previous=None):
        from .storage_space import boundary
        report = await self.storage.sample(force=force, **({"previous": previous} if previous is not None else {}))
        minimum = self.config.load().cleanup.min_free_bytes
        self.store.checkpoint(rid, "resources/storage", {"minimum_free_bytes": minimum, **report})
        error = boundary(report, minimum, "storage")
        status = ("unknown" if report["errors"] else "low" if error else "ready",
                  tuple(row["name"] for row in report["volumes"] if row["free"] < minimum))
        if status != self._storage_status:
            safe_event(self.store, rid, "resources.space_" + status[0],
                       {"minimum_free_bytes": minimum, **report})
            self._storage_status = status
        return report

    async def _storage_boundary(self, rid, phase, *, force=True):
        from .storage_space import boundary, recheck_interop
        report = await self._storage_observation(rid, force=force)
        minimum = self.config.load().cleanup.min_free_bytes
        error = boundary(report, minimum, phase)
        if error and recheck_interop(report, minimum):
            # Preserve the exact failed observation before another OS call.
            # This is a read-only recheck, never capacity proof or user consent.
            initial = {"phase": phase, "minimum_free_bytes": minimum, "observation": report}
            key = "resources/storage-rechecks/" + digest(initial)
            self.store.checkpoint(rid, key, initial)
            self.store.event(rid, "resources.interop_recheck", {"checkpoint": key, **initial})
            report = await self._storage_observation(rid, force=True, previous=report)
            minimum = self.config.load().cleanup.min_free_bytes
            error = boundary(report, minimum, phase)
            no_progress = bool(error and recheck_interop(report, minimum))
            result = {"phase": phase,
                "minimum_free_bytes": minimum, "observation": report,
                "outcome": "blocked" if error else "ready", "no_progress": no_progress}
            self.store.checkpoint(rid, key + "/result", result)
            self.store.event(rid, "resources.interop_recheck_finished", {"checkpoint": key + "/result", **result})
            if no_progress:
                error.requirement.reason += "（WSL 与 Windows 通信超时，自动重新核验后仍无进展）"
                error.requirement.action = "核查 WSL 与 Windows 的互操作连接；保留当前迭代和两次查询证据。未知容量不能视为充足。"
        if error and not report["errors"]:
            # Preserve the existing attempt to reclaim registered disposable
            # resources before pausing. Host queries never run under gc/DB locks.
            self.resources.collect()
            report = await self._storage_observation(rid, force=True)
            error = boundary(report, self.config.load().cleanup.min_free_bytes, phase)
        if error:
            raise error

    async def _collect_periodically(self, rid, owner):
        elapsed = 0
        while True:
            await asyncio.sleep(1)
            if self.store.get(rid, "control/cancel"):
                owner.cancel()
                return
            elapsed += 1
            try:
                if elapsed >= self.config.load().cleanup.interval_seconds:
                    # Observe/warn while active; block only at a natural dispatch
                    # boundary, preserving the existing cancellation/retry contract.
                    await self._storage_observation(rid, force=True)
                    self.resources.collect()
                    # A full graph scan holds the SQLite writer lock and the
                    # event loop needed by active checks' output and deadlines.
                    # Recheck after the awaited observation; batches can overlap.
                    if self.store.run(rid)["status"] != "WAITING_USER" and not self._active_check_batches:
                        self.resources.collect_artifacts_safely()
                    elapsed = 0
            except Exception as exc:
                # Maintenance cannot remove the only cancellation observer.
                from .progress import safe_event
                safe_event(self.store, rid, "maintenance.failed", {"error_type": type(exc).__name__})
                elapsed = 0

    async def _ask(self, rid, key, prompt, artifact_hash="", interaction=None, *, _receipt_out=None) -> str:
        from .codex_ordinary_scope import active as ordinary_codex
        if ordinary_codex(self.store.root) is not None:
            raise PolicyViolation("Isolated Codex review cannot enter unrelated interactive workflow")
        from .output_limit_recovery import Incident
        incident = Incident(self.store, rid)
        if incident.active():
            raise incident.stop("another_decision_required")
        prompt = question_text(prompt)
        if interaction is None:
            interaction = {"kind": "text"}
        if interactive_question({"key": key, "interaction": interaction}):
            question = self.store.request(rid, key, prompt, artifact_hash, interaction)
        else:
            receipts = [q for q in self.store.decision_questions(rid, [key])
                        if q["artifact_hash"] == artifact_hash and q["answer"] is not None]
            if len(receipts) != 1:
                raise RecoveryStopped("未找到与本次操作匹配的已提交答复，已保留原记录。")
            question = self.store.question(receipts[0]["id"])
            if question["superseded"] or question["prompt"] != prompt or question["interaction"] != interaction:
                raise StateConflict("原答复所绑定的问题已经变化。")
        if question["answer"] is None and self.store.run(rid)["status"] != "WAITING_USER":
            self.store.update(rid, status="WAITING_USER")
        if question["answer"] is None:
            hint = (f"aa2 respond --project {shlex.quote(str(self.project))} --request {question['id']}"
                    + (f" --artifact {artifact_hash}" if key == "prototype-approval" else "")
                    + (" --answer <选项>" if interaction["kind"] == "choice" else " --answer-file <文本文件>"))
            self.store.event(rid, "question.waiting", {"label": "等待用户审核原型" if key == "prototype-approval" else "等待用户输入",
                             "prompt": prompt, "interaction": interaction, "reply_hint": hint})
        while question["answer"] is None:
            if self.question_handler:
                async with self.question_lock:
                    question = self.store.question(question["id"])
                    if not question or question["superseded"]:
                        raise asyncio.CancelledError()
                    if question["answer"] is not None:
                        break
                    async def external_answer():
                        while True:
                            current = self.store.question(question["id"])
                            if not current or current["superseded"]:
                                raise asyncio.CancelledError()
                            if current["answer"] is not None:
                                return current["answer"]
                            await asyncio.sleep(self.config.load().execution.wait_poll_seconds)
                    tasks = [asyncio.create_task(self.question_handler(question)), asyncio.create_task(external_answer())]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        answer = next(iter(done)).result()
                        try:
                            self.store.answer(question["id"], answer, artifact_hash)
                        except AA2Error:
                            # Only a competing valid response may win this race.
                            current = self.store.question(question["id"])
                            if current["answer"] is None:
                                raise
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
            else:
                await asyncio.sleep(self.config.load().execution.wait_poll_seconds)
            question = self.store.question(question["id"])
            if not question or question["superseded"]:
                raise asyncio.CancelledError()
            if self.store.run(rid)["status"] == "CANCELLED":
                raise AA2Error("Iteration cancelled")
        self.store.update(rid, status="RUNNING")
        answer = question["answer"]
        if question["interaction"].get("kind") == "choice":
            answer = next(o["value"] for o in question["interaction"]["options"] if o["key"] == answer)
        if question["interaction"].get("pause_on") == question["answer"]:
            # A pause is not a reusable confirmation on the next resume.
            self.store.supersede_questions(rid, key, include_answered=True)
            raise asyncio.CancelledError()
        if _receipt_out is not None:
            from copy import deepcopy
            _receipt_out['question'] = deepcopy(question)
        return answer

    def _prototype_reentry_context(self, rid, work, context, *, review=False):
        context = {**context}
        pending = self.store.get(rid, "prototype/pending", {})
        transition_work = (Path(pending["integration"]) if pending.get("output_protocol") == "workspace-files-v1" else None)
        variant = pending.get("variant")
        if variant:
            context["prototype_version"] = variant
            if variant["replans"] == self.store.run(rid)["data"].get("replans", 0):
                context.pop("controller_prototype_reentry", None)
                return context
        retained = PrototypeReentry(self).context(rid, work, include_decision=not review, transition_work=transition_work)
        if retained:
            if review:
                retained = {**retained, "instruction": (
                    "Read the complete historical proposals and their bound reviews/reasons for read-only comparison "
                    "with the current candidate and requirements. Independently check preserved obligations; do not "
                    "generate changes, infer coverage from counts, or treat historical proposals/consent as current "
                    "acceptance. These references grant no gate approval; current browser evidence, independent "
                    "review and applicable human consent remain required.")}
            context["controller_prototype_reentry"] = retained
        else:
            context.pop("controller_prototype_reentry", None)
        return context

    def _prototype_review_context(self, rid, work, context):
        context = {k: v for k, v in context.items() if k != "controller_acceptance_schedule"}
        controlled = prototype_context(self, rid)
        spec = self.store.get(rid, "clarify", {})
        actions = context.get("prototype", {}).get("browser_actions", [])
        visual = UIDesign(self.store, self.artifacts).context(rid, spec, controlled["prototype_requirement_source"],
                                                               prototype=True)
        from .clause_migration import schedule
        clauses = schedule(self.store, rid, spec, "prototype")
        if clauses is not None:
            controlled["controller_acceptance_schedule"] = clauses
            controlled["prototype_requirement_source"] = self.approvals.review_source(
                rid, controlled["prototype_requirement_source"], clauses)
        basis = review_basis(controlled["prototype_requirement_source"], spec,
                             prototype_identity(work, actions), context.get("browser_evidence", []), visual.get("ui_design"),
                             document_reader=self.authority.document_text, schedule=clauses)
        rendered = self._prototype_reentry_context(rid, work, {
            **context, **controlled, **visual, "specification": spec, "prototype_review_basis": basis}, review=True)
        from .prototype_reading import KEY, reading_contract
        rendered.pop(KEY, None)
        if reading := reading_contract(rendered):
            rendered[KEY] = reading
        return rendered

    def _validate_stage_response(self, result, stage, context, rid):
        if stage == "provider_research" and isinstance(result, DocumentResult):
            validate_research_output(result.model_dump())
            ResearchAcquisitionRecovery(self).validate(rid, result)
        if stage == "clarify" and isinstance(result, IntakeResult):
            validate_brief(result.model_dump(), context.get("raw_requirements", ""),
                           context.get("submitted_answers", []), required=not result.questions)
        if stage != "review" or context.get("review_kind") != "prototype":
            if self.authority.consumes(type(result)):
                try:
                    self.authority.validate(rid, result, context)
                except InvalidAuthorityReview as exc:
                    ref = self.artifacts.put({"response": exc.response, "validation": exc.details,
                        "basis": context.get("controller_review_basis")}, "invalid-authority-review")
                    exc.details = {**exc.details, "response_ref": ref}
                    self.store.event(rid, "review.authority_invalid", {"code": exc.details["code"], "artifact": ref})
                    raise
            return result
        from .prototype_review_completion import PrototypePart
        if isinstance(result, PrototypePart):
            return result
        return validate_provider_review(result, context, store=self.store, artifacts=self.artifacts, run=rid)

    def _prototype_rejection(self, review, *, product_replan=True, research_gaps=()):
        review = PrototypeReview.model_validate(review.model_dump() if hasattr(review, "model_dump") else review)
        owner, reason = rejection(review, research_gaps=research_gaps)
        if owner == "controller":
            ref = self.artifacts.put(review.model_dump(), "prototype-capability-gap")
            raise HumanIntervention(HumanRequirement(kind="external_input", reason=reason,
                action="核对所引用的真实要求及当前阶段；通过正式职责修订或补足能力，不能执行候选采集脚本或忽略要求。",
                resume_condition="重新核验要求来源、实际能力和原型证据；确认本身不替代验收。",
                evidence_refs=[ref["hash"]], evidence={"review": ref}),
                reason_code="prototype_evidence_capability_unavailable", phase="prototype")
        if product_replan or owner != "prototype":
            findings = {f.kind for f in review.findings if f.owner == owner}
            diagnostic = ("prototype_review_scope" if owner == "clarify" else
                          "prototype_review_defect_and_gap" if {"defect", "evidence_gap"} <= findings else
                          "prototype_review_defect" if "defect" in findings else "prototype_review_gap")
            raise Replan(owner, reason, diagnostic=diagnostic, repair_review=digest(review.model_dump()))

    def _prepare_invocation_context(self, stage, context, schema, workspace, rid, key, workspace_access=None):
        """The same controlled input preparation is used for calls and exact receipt checks."""
        from .clause_migration import ScheduleAssessment, ScheduleProposal
        from .repair_history import InteractionAssessment, MethodAssessment, RepairAssessment

        if schema in (ScheduleProposal, ScheduleAssessment, RepairAssessment, MethodAssessment, InteractionAssessment):
            return context, schema
        if workspace_access and workspace_access.purpose in {
                "visual_nomination", "visual_compositions", "visual_comparison", "visual_direction", "visual_alternatives"}:
            return context, schema
        if stage == "provider_research":
            # Refresh only at a new logical call. ProposalRecovery keeps this input frozen.
            context = {**context, "submitted_answers": self.store.submitted_answers(rid),
                       "controller_research_output": research_output_contract(
                           "workspace-files-v1" if workspace_access is not None and workspace_access.candidate else None)}
            acquisition = ResearchAcquisitionRecovery(self).context(rid)
            if acquisition:
                context[RESEARCH_ACQUISITION_CONTEXT] = acquisition
        elif stage == "review" and context.get("review_kind") == "research":
            research = context.get("research")
            context = {**context, "controller_research_output": research_output_contract(
                research.get("output_protocol") if isinstance(research, dict) else None)}
        purpose = context.get("review_kind", "implementation") if stage == "review" else stage
        from .web_guidance import guidance_context
        guidance = guidance_context(self, rid, purpose, context)
        if guidance:
            context = {**context, "web_guidance": guidance}
        if stage == "verify" and "implemented_visuals" in context and "ui_comparison" not in context:
            plan = self.store.get(rid, "plan")
            if plan:
                context = {**context, **UIComparison(self).final(rid, parse_plan(plan), context["implemented_visuals"])}
        if purpose in UI_PURPOSES and not (stage == "review" and purpose == "prototype"):
            spec = self.store.get(rid, "clarify", {})
            controlled = prototype_context(self, rid)
            context = {**context, **UIDesign(self.store, self.artifacts).context(
                rid, spec, controlled["prototype_requirement_source"], prototype=stage == "prototype")}
        if purpose == "design" and UIComparison(self).reference(rid):
            context = {**context, "controller_formal_ui_selection": (
                "Determine the formal framework and components from accepted user requirements, the existing app "
                "and project needs. The approved static prototype supplies the visual and interaction baseline. "
                "Prototype asset choices are only mandatory when an accepted formal requirement specifies them.")}
        if stage == "prototype":
            context = {**context, **prototype_context(self, rid),
                       "controller_prototype_output": prototype_output_contract(
                           "workspace-files-v1" if workspace_access is not None and workspace_access.candidate else None)}
            context = self._prototype_reentry_context(rid, workspace, context)
        elif stage == "review" and context.get("review_kind") == "prototype":
            context = self._prototype_review_context(rid, workspace, context)
            schema = PrototypeReview
        if stage in {"design", "implement", "verify", "recovery_diagnosis"} or (stage == "review" and
                context.get("review_kind", "implementation") in {
                    "design", "plan", "plan_patch", "implementation", "test_changes", "recovery_diagnosis"}):
            catalog = capability_catalog(shared_browsers=self.config.load().shared_cache.enabled)
            if stage == "recovery_diagnosis":
                frozen = self.store.get(rid, "recovery/invocation-inputs/" + digest([stage, key]))
                if frozen:
                    # Additive protocol guidance must not mutate an already frozen
                    # diagnosis (including interrupted calls predating this catalog).
                    catalog = frozen["context"].get("controller_evidence_capabilities")
            if catalog is not None:
                context = {"controller_evidence_capabilities": catalog, **context}
        if stage in {"clarify", "provider_research", "design", "plan", "implement"}:
            context = {**context, "controller_authority_scope": self.authority.author_scope(rid, stage)}
        elif stage in {"prototype", "readme"}:
            from .clause_migration import schedule
            allocation = schedule(self.store, rid, self.store.get(rid, "clarify") or {}, stage)
            if allocation is not None:
                context = {**context, "controller_acceptance_schedule": allocation}
        if stage in {"design", "plan", "implement", "verify", "recovery_diagnosis", "decision", "review"}:
            from .collection import capture_contract
            frozen = (self.store.get(rid, "recovery/invocation-inputs/" + digest([stage, key]))
                      if stage in {"recovery_diagnosis", "decision"} else None)
            # An additive contract cannot rewrite or recount an old logical call.
            patch_prefix = {"plan": "recovery/patch/", "review": "recovery/patch-review/"}.get(stage)
            patch_frozen = (self.store.get(rid, "recovery/patch-context/" + key[len(patch_prefix):])
                            if patch_prefix and key.startswith(patch_prefix) else None)
            if patch_frozen is not None:
                # Only these recorded logical calls share a frozen policy.
                # A new authority-reaudit must still receive the current budget.
                # Absence in a legacy patch-context remains meaningful.
                budget = patch_frozen.get("controller_attachment_capture")
            else:
                budget = (frozen["context"].get("controller_attachment_capture") if frozen
                          else capture_contract(self.store.root))
            if budget is not None:
                context = {**context, "controller_attachment_capture": budget}
            if frozen:
                old_approval = frozen["context"].get("prototype_approval")
                approval = context.get("prototype_approval")
                if (isinstance(old_approval, dict) and isinstance(approval, dict)
                        and "browser_actions" not in old_approval):
                    # Preserve an old logical call's exact input; new operations
                    # receive the body. All original consent fields still bind.
                    context = {**context, "prototype_approval": {
                        name: value for name, value in approval.items() if name != "browser_actions"}}
        context, schema = self.authority.prepare(rid, stage, context, schema, workspace, key)
        return context, schema

    async def _invoke(self, stage, context, schema, workspace, rid, key, fresh=False, *, interactive_retry=True,
                      _incident_acceptance=None, workspace_access=None, _persisted_only=False):
        from .candidate_environment_prerequisite import forbid_readiness_provider
        forbid_readiness_provider()
        from .candidate_environment_failure import require_plan_author_dispatch
        require_plan_author_dispatch(stage, workspace, rid, workspace_access)
        from .candidate_final_recovery import access_for
        final_access = access_for(stage, workspace, rid)
        if final_access is not None:
            if workspace_access not in (None, final_access):
                raise StateConflict("Final recovery read-only invocation binding changed")
            workspace_access = final_access
        from .candidate_environment_failure import diagnosis_access
        failed_access = diagnosis_access(stage, workspace, rid)
        if failed_access is not None:
            if workspace_access not in (None, failed_access):
                raise StateConflict("Failed environment diagnostic read binding changed")
            workspace_access = failed_access
        raw_context = context
        context, schema = self._prepare_invocation_context(stage, raw_context, schema, workspace, rid, key, workspace_access)
        if workspace_access is not None and workspace_access.purpose == "protection_review":
            from .ordinary_provider_ticket import bind_protection_wire
            bind_protection_wire(self.store, stage, rid, key, workspace_access, raw_context, context, schema)
        elif workspace_access is not None and workspace_access.purpose == "prototype_review":
            from .ordinary_provider_ticket import bind_prototype_review_wire
            bind_prototype_review_wire(self.store, stage, rid, key, workspace_access, raw_context, context, schema)
        elif workspace_access is not None and workspace_access.purpose == "final_review":
            from .ordinary_provider_ticket import bind_final_review_wire
            bind_final_review_wire(self.store, stage, rid, key, workspace_access, raw_context, context, schema)
        elif workspace_access is not None and workspace_access.purpose == "plan_review":
            from .environment_plan_repair import bind_review_wire
            bind_review_wire(self.store, workspace_access.candidate, key, raw_context, context, schema)
        from .candidate_initial_repair import require_dispatch as require_initial_repair_entry
        require_initial_repair_entry(self.store, stage, context, schema, workspace, rid, key, workspace_access)
        from .output_limit_recovery import Incident
        incident = Incident(self.store, rid)
        if incident.active():
            with incident.workflow_call(self, stage, context, schema, workspace, key, _incident_acceptance):
                result = await self._invoke_once(stage, context, schema, workspace, rid, key, fresh,
                                                interactive_retry=False)
        elif (workspace_access is not None and workspace_access.mode == "read_only"
                and workspace_access.candidate is not None and self.authority.consumes(schema)
                and not _persisted_only and workspace_access.purpose != "metadata_correction"
                and stage not in {"decision", "recovery_diagnosis", "material_probe"}
                and not context.get("patch_repair")):
            result = await ProposalRecovery(self).invoke(stage, context, schema, workspace, rid, key, fresh,
                workspace_access=workspace_access, interactive_retry=False)
        elif _persisted_only or not interactive_retry or stage in {"decision", "recovery_diagnosis", "material_probe"} or context.get("patch_repair"):
            result = await self._invoke_once(stage, context, schema, workspace, rid, key, fresh,
                                           interactive_retry=interactive_retry, workspace_access=workspace_access,
                                           _persisted_only=_persisted_only)
        else:
            result = await ProposalRecovery(self).invoke(stage, context, schema, workspace, rid, key, fresh)
        if self.authority.consumes(type(result)) and context.get("controller_review_basis"):
            from .coverage_rereview import defers_dispute
            from .ordinary_coverage_recovery import defers_design_dispute

            # The design gate handles a format-corrected verdict without routing a source dispute.
            if (not defers_dispute(self.store, rid, stage, key)
                    and not defers_design_dispute(self, rid, stage, key, workspace_access, result)):
                self.authority.route_dispute(rid, result)
        return result

    async def _invoke_once(self, stage, context, schema, workspace, rid, key, fresh=False, *, interactive_retry=True,
                           logical_operation=None, logical_context=None, workspace_access=None, _persisted_only=False):
        from functools import partial

        from .provider_recovery import ProviderRecovery
        invoke = partial(self._invoke_physical, stage, context, schema, workspace, rid, key, fresh,
                         interactive_retry=interactive_retry, logical_operation=logical_operation,
                         logical_context=logical_context, workspace_access=workspace_access,
                         _persisted_only=_persisted_only)
        if (isinstance(self.agent, ProviderRouter) and fresh and not _persisted_only
                and workspace_access and workspace_access.candidate and workspace_access.mode == "read_only"
                and not key.startswith(("prototype-review/reassess/", "prototype-admission-review/"))
                and "/operator-rereview/" not in key and "/response-retry/" not in key):
            return await ProviderRecovery(self, rid, key, reader=(context, schema, workspace_access)).invoke(invoke)
        return await invoke()

    async def _invoke_physical(self, stage, context, schema, workspace, rid, key, fresh, *, interactive_retry,
                               logical_operation, logical_context, workspace_access, _persisted_only):
        from .coverage_rereview import require_only_child

        require_only_child(key)
        invocation_key = "invocation/" + key
        writing = workspace_access is not None and workspace_access.mode == "candidate_write"
        source_before = digest(workspace_access.input_seal) if writing else tree_hash(workspace)
        saved = self.store.get(rid, invocation_key, {})
        if not isinstance(saved, dict):
            raise StateConflict('Invocation receipt was cleared or has an unknown shape; preserve its original evidence before any call')
        from .output_limit_recovery import Incident
        historical = Incident(self.store, rid).replay_call(stage, context, schema, workspace, key, self.sandbox)
        if historical is not None:
            result = self._validate_stage_response(historical, stage, context, rid)
            self.authority.record(rid, result, context, logical_operation or key)
            return result
        native = isinstance(self.agent, ProviderRouter)
        if native:
            ordinary = self._retained_ordinary_completion(stage, context, schema, workspace, rid, key,
                                                         workspace_access, source_before, saved)
            if ordinary is not None:
                cfg, execution, identity, response, raw = ordinary
                result = self._validate_stage_response(response, stage, context, rid)
                if raw:
                    return self._record_invocation(rid, key, stage, context, schema, result, workspace, source_before,
                        identity, cfg, execution, workspace_access, logical_operation, logical_context, None)
                self.authority.record(rid, result, context, logical_operation or key)
                return result
        protocol = saved.get("execution_protocol")
        legacy_provider_receipt = native and bool(saved) and protocol is None
        if native and protocol not in (None, ORDINARY_EXECUTION_PROTOCOL):
            raise StateConflict("Unknown provider invocation receipt protocol; preserve the original evidence")


        logical = None
        if stage in {"decision", "recovery_diagnosis"}:
            logical_key = "recovery/invocation-inputs/" + digest([stage, key])
            logical = self.store.get(rid, logical_key)
            if logical:
                if (logical["source_hash"] != source_before
                        or invocation_contract(logical["context"]) != invocation_contract(context)):
                    raise StateConflict("Recovery invocation source changed; preserve its frozen request and response")
                # Logical operation keys are immutable; prompt/provenance versions
                # cannot regenerate an already completed operation on restart.
                context = logical["context"]
                if (saved.get("result") and (saved.get("logical_input") == logical_key
                        or digest(saved) != logical["previous_invocation"])):
                    if saved.get("cleanup_record"):
                        self.sandbox.confirm_record(saved["cleanup_record"])
                    return schema.model_validate(saved["result"])
            elif not legacy_provider_receipt:
                logical = {"source_hash": source_before, "context": context, "previous_invocation": digest(saved)}
                self.store.checkpoint(rid, logical_key, logical)
        invocation_config = self.config.load()

        def execution_for(group):
            if legacy_provider_receipt:
                return self.agent.historical_public_identity(group, invocation_config)
            return self.agent.execution_identity(group) if native else None

        execution = execution_for(stage)
        identity = invocation_identity(stage, context, schema, workspace, invocation_config, source_before, execution)
        compatible = self.authority.invocation_identities(stage, context, schema, workspace,
            invocation_config, source_before, execution, saved)
        from .prototype_reading import KEY as prototype_reading_key
        from .prototype_reading import reading_contract as prototype_reading_contract
        if (stage == "review" and context.get("review_kind") == "prototype"
                and context.get(prototype_reading_key) == prototype_reading_contract(context)
                and context.get(prototype_reading_key)):
            legacy = {k: v for k, v in context.items() if k != prototype_reading_key}
            old_identity = invocation_identity(stage, legacy, schema, workspace,
                                              invocation_config, source_before, execution)
            if saved.get("identity") == old_identity and saved.get("result"):
                from .prototype_review import InvalidPrototypeReview, validate_review
                try:
                    validate_review(saved["result"], context["prototype_review_basis"],
                                    context["prototype_requirement_source"])
                except InvalidPrototypeReview:
                    pass
                else:
                    compatible.add(old_identity)
        if stage == "recovery_diagnosis":
            old_execution = execution_for("review")
            compatible.add(invocation_identity("review", context, schema, workspace, self.config.load(), source_before, old_execution))
            # Older review receipts may predate either known guidance addition.
            # Each encoding still binds every factual input, source, schema,
            # configuration and provider identity; unknown fields stay intact.
            legacy_contexts = []
            if current_catalog(context.get("controller_evidence_capabilities")):
                legacy_contexts.append({k: v for k, v in context.items()
                                        if k != "controller_evidence_capabilities"})
            if context.get("controller_attachment_capture") is not None:
                from .collection import capture_contract
                if context["controller_attachment_capture"] == capture_contract(self.store.root):
                    legacy_contexts.extend({k: v for k, v in candidate.items()
                                            if k != "controller_attachment_capture"}
                                           for candidate in [context, *legacy_contexts])
            for legacy in legacy_contexts:
                compatible.add(invocation_identity("review", legacy, schema, workspace,
                    invocation_config, source_before, old_execution))
                compatible.add(invocation_identity(stage, legacy, schema, workspace,
                    invocation_config, source_before, execution))
        if (saved.get("identity") in compatible and saved.get("result")
                and saved.get("execution_provider", saved.get("provider", invocation_config.active_provider))
                    == invocation_config.active_provider):
            if saved.get("cleanup_record"):
                self.sandbox.confirm_record(saved["cleanup_record"])
            result = self._validate_stage_response(schema.model_validate(saved["result"]), stage, context, rid)
            from .codex_ordinary_scope import active as ordinary_codex
            ordinary = ordinary_codex(self.store.root)
            if ordinary is not None and isinstance(self.agent,ProviderRouter):
                ordinary.require_call(self.agent,rid,key,workspace,workspace_access)
                from .provider_cleanup import require
                with self.store.connect() as db:
                    get = lambda name: self.store.checkpoint_get_db(db,rid,name)
                    infra = get("infra/"+key+"/"+ordinary.provider) or {}
                    provider_result = get("provider-result/"+key) or {}
                    attempt = provider_result.get("attempt")
                    if (not attempt or not saved.get("artifact") or saved["artifact"]!=provider_result.get("artifact")
                            or saved["identity"]!=identity or infra.get("kind")!="ordinary_isolated_codex"
                            or infra.get("pending") is not False or infra.get("attempt")!=attempt):
                        raise StateConflict("Ordinary Codex retained review has no complete protected transport")
                    selected=self.config.resolve("review",ordinary.provider,isolated_native=True)
                    cleanup = require(self.store,rid,{"attempt":attempt,"operation":key,"stage":stage,
                        "provider":ordinary.provider,"config_hash":selected["fingerprint"]},db=db)
                    receipt=saved.get("provider_receipt") or saved
                    if (cleanup["outcome"]!="success" or cleanup["input_identity"]!=saved["identity"]
                            or cleanup["supervisor"]!=receipt.get("cleanup_record")
                            or receipt.get("attempt")!=attempt):
                        raise StateConflict("Ordinary Codex retained review lost its exact managed cleanup")
                if not legacy_provider_receipt and not saved.get("provider_receipt"):
                    return self._record_invocation(rid,key,stage,context,schema,result,workspace,source_before,identity,
                                                   invocation_config,execution,workspace_access,logical_operation,
                                                   logical_context,logical_key if logical else None)
            self.authority.record(rid, result, context, logical_operation or key)
            return result
        if legacy_provider_receipt and any(saved.get(field) for field in ("result", "attempt", "provider_receipt")):
            raise StateConflict("Retained provider invocation does not match its historical public inputs; no redispatch")
        if _persisted_only:
            raise StateConflict("Persisted legacy invocation no longer matches its exact inputs; no new legacy author was dispatched")
        await self._storage_boundary(rid, "provider")
        if not key.startswith("prototype-admission-review/"):
            self.store.update(rid, stage=stage)
        try:
            from .candidate_generator_review import require_dispatch as require_generator_review_dispatch
            require_generator_review_dispatch(stage, workspace, rid, key)
            from .delivery_design_reentry import require_dispatch as require_design_reentry_dispatch
            require_design_reentry_dispatch(stage, workspace, rid, key, workspace_access)
            from .delivery_design_reentry import require_plan_dispatch as require_design_plan_dispatch
            require_design_plan_dispatch(stage, workspace, rid, key, workspace_access, context=context, schema=schema)
            from .delivery_design_reentry import require_task_inspection_dispatch
            require_task_inspection_dispatch(stage, workspace, rid, key, workspace_access, context=context, schema=schema)
            from .recovery_policy import require_readonly_decision_dispatch
            require_readonly_decision_dispatch(stage, workspace, rid, key, workspace_access)
            from .candidate_initial_repair import require_dispatch as require_initial_repair_dispatch
            require_initial_repair_dispatch(self.store, stage, context, schema, workspace, rid, key, workspace_access,
                boundary='agent', identity=identity)
            from .candidate_preparation_review import require_dispatch as require_preparation_review_dispatch
            require_preparation_review_dispatch(stage, workspace, rid, key, workspace_access,
                context=context, schema=schema, boundary='engine')
            result = await self.agent.invoke(stage, context, schema, workspace, rid, key, fresh,
                **({"access": workspace_access} if workspace_access is not None else {}))
        except ProviderError as exc:
            if not interactive_retry or isinstance(exc, InvalidStructuredResponse):
                raise
            from .recovery_notices import provider_interruption
            outage = provider_interruption(exc, stage, invocation_config.active_provider)
            if not outage or workspace_access is not None or native:
                raise
            await self._ask(rid, f"provider/{key}", outage, digest([identity, outage]), external_retry_choices())
            self.store.supersede_questions(rid, f"provider/{key}", include_answered=True)
            if tree_hash(workspace) != source_before or self.config.load() != invocation_config:
                raise StateConflict("模型服务中断后，项目或配置已发生变化。")
            await self._storage_boundary(rid, "provider", force=True)
            result = await self.agent.invoke(stage, context, schema, workspace, rid, key, fresh)
        if not writing and tree_hash(workspace) != source_before:
            self.store.checkpoint(rid, "invocation-drift/" + key, {"source_hash": source_before,
                "proposal": self.artifacts.put(result.model_dump(mode="json"), "unaccepted_proposal")})
            from .prompt_rules import is_review
            raise PolicyViolation("Review source is stale because source changed; preserving the old response and user changes"
                                  if is_review(stage) else
                                  "Workspace changed while generating a candidate; preserving user changes")
        if writing:
            try:
                result = schema.model_validate(result.model_dump())
                from .authoring import require_repair_account
                require_repair_account(result, context.get("workspace_authoring", {}).get("repair_basis"))
            except ValueError as exc:
                raise InvalidStructuredResponse("Direct authors must return metadata matching the requested schema") from exc
        result = self._validate_stage_response(result, stage, context, rid)
        return self._record_invocation(rid,key,stage,context,schema,result,workspace,source_before,identity,
                                       invocation_config,execution,workspace_access,logical_operation,logical_context,
                                       logical_key if logical else None)

    def _retained_ordinary_completion(self, stage, context, schema, workspace, rid, key, access, source, saved, *,
                                      require_retired_cleanup=False, db=None, design_correction=False,
                                      cached_original_design=False):
        """Recover a committed ordinary result without looking up today's native runtime."""
        from .models import strict_schema
        from .provider_cleanup import require as require_cleanup

        raw = "ordinary_transport" in saved
        receipt = saved if raw else saved.get("provider_receipt")
        has_receipt = isinstance(receipt, dict) and "ordinary_transport" in receipt
        result_key = "provider-result/" + key
        with (self.store.connect() if db is None else nullcontext(db)) as connection:
            if db is None:
                connection.execute("BEGIN")
            db = connection
            get = lambda name: self.store.checkpoint_get_db(db, rid, name)
            published = get(result_key)
            cfg = self.config.load()
            if not (has_receipt or isinstance(published, dict) and "ordinary_transport" in published):
                from .provider_recovery import replacing
                if any(isinstance(prior := get("infra/" + key + "/" + provider), dict)
                       and prior.get("kind") == "ordinary_shared_provider"
                       and not replacing(self.store, rid, key, prior) for provider in cfg.providers):
                    raise StateConflict("Retained ordinary provider claim has no exact committed result; no redispatch")
                return None
            provider = saved.get("provider") if raw else saved.get("execution_provider")
            selection = cfg.providers.get(provider) if isinstance(provider, str) else None
            transport = receipt.get("ordinary_transport") if has_receipt else None
            if (not isinstance(transport, dict) or set(transport) != {
                    "version", "kind", "selection", "owner", "request", "schema", "access", "source_seal",
                    "logical_attempt", "engine_identity"} or type(transport["version"]) is not int
                    or transport["version"] not in (1, 2) or any(
                    type(value) is not str or not value for name, value in transport.items() if name != "version")
                    or not selection or provider != cfg.active_provider or transport["kind"] != selection.kind
                    or not isinstance(published, dict) or published.get("ordinary_transport") != transport
                    or get("invocation/" + key) != saved or access is None or access.candidate is None
                    or access.candidate.run != rid or access.candidate.source != str(workspace) or access.input_seal is None
                    or not raw and (saved.get("execution_protocol") != ORDINARY_EXECUTION_PROTOCOL
                        or receipt.get("version") != 1 or saved.get("recovered_from"))):
                raise StateConflict("Retained ordinary provider completion is incomplete or no longer owns this operation")
            writing = access.mode == "candidate_write"
            access_hash, schema_wire = digest(access.model_dump()), strict_schema(schema)
            execution = digest([ORDINARY_EXECUTION_PROTOCOL, stage, transport["selection"]])
            claim = get("infra/" + key + "/" + provider)
            if design_correction and transport["version"] != 2:
                raise StateConflict("Managed architecture result lost its original issued identities")
            if transport["version"] == 2:
                from .design_rejection import retained_config

                cfg = retained_config(cfg, stage, key, access, claim, transport, receipt,
                                      design_correction=design_correction)
            from .model_selection import historical_config

            if (isinstance(claim, dict) and claim.get("run") == rid
                    and claim.get("operation") == key and claim.get("stage") == stage):
                cfg = historical_config(self.config, cfg, db, get, claim, transport["selection"],
                    lambda prior: invocation_identity(stage, context, schema, workspace, prior, source, execution)
                    == transport["engine_identity"])
            identity = invocation_identity(stage, context, schema, workspace, cfg, source, execution)
            before = cfg.config_revision - 1
            if (cached_original_design and transport["version"] == 1 and not raw
                    and transport["engine_identity"] != identity
                    and _SAME_PROVIDER_DESIGN_RESUME.get() == (self, rid, provider, before)):
                from .ordinary_coverage_recovery import v1_design_revision

                admission = self.store.run(rid)["data"].get("config")
                admitted = admission.get("config_revision") if isinstance(admission, dict) else None
                remembered = v1_design_revision(get, provider, key, saved, cfg.config_revision)
                # Both invocation identities and the managed cleanup must agree.
                for revision in (before, remembered, admitted):
                    if type(revision) is not int or not 0 <= revision < cfg.config_revision:
                        continue
                    previous = cfg.model_copy(update={"config_revision": revision})
                    previous_identity = invocation_identity(stage, context, schema, workspace, previous, source, execution)
                    if previous_identity == transport["engine_identity"]:
                        cfg, identity = previous, previous_identity
                        break
            transport_identity = invocation_identity(stage, context, schema, workspace, cfg, source,
                digest(["ordinary-shared-transport-v1", provider, transport["selection"]]))
            if (transport["request"] != digest([context, schema_wire]) or transport["schema"] != digest(schema_wire)
                    or transport["access"] != access_hash or transport["source_seal"] != digest(access.input_seal)
                    or transport["engine_identity"] != identity or receipt.get("identity") != transport_identity
                    or saved.get("workspace_access") != access_hash or not raw and saved.get("identity") != identity
                    or not raw and not writing and saved.get("candidate_seal") != access.candidate.seal
                    or any(type(receipt.get(field)) is not str or not receipt[field]
                           for field in ("attempt", "cleanup_record"))
                    or published.get("attempt") != receipt["attempt"] or not saved.get("artifact")
                    or published.get("artifact") != saved["artifact"] or receipt.get("artifact") != saved["artifact"]):
                raise StateConflict("Retained ordinary provider completion differs from the exact request, source, or artifact")
            attempt, supervisor = receipt["attempt"], receipt["cleanup_record"]
            expected_claim = {"version": 1, "kind": "ordinary_shared_provider", "status": "completed", "pending": False,
                "run": rid, "stage": stage, "operation": key, "provider": provider,
                "role": "author" if writing else "read_only", "attempt": attempt,
                "logical_attempt": transport["logical_attempt"], "owner": transport["owner"],
                "process_record": supervisor}
            if (not isinstance(claim, dict) or ("issuance" in claim) != (transport["version"] == 2) or any(
                    claim.get(field) != value for field, value in expected_claim.items())):
                raise StateConflict("Retained ordinary provider completion lost its completed managed claim")
            from .provider_recovery import require_completion
            require_completion(self.store, db, rid, key, claim, transport)
            cleanup = require_cleanup(self.store, rid, {"attempt": attempt, "operation": key, "stage": stage,
                "provider": provider, "config_hash": transport["selection"]}, db=db)
            if (cleanup["outcome"] != "success" or cleanup["supervisor"] != supervisor
                    or cleanup["input_identity"] != transport_identity
                    or writing and get("candidate-cleanup/" + transport["logical_attempt"]) != {
                        "version": 1, "attempt": transport["logical_attempt"], "transport_attempt": attempt,
                        "status": "cleaned", "supervisor": supervisor, "lease": access.lease, "outcome": "success"}):
                raise StateConflict("Retained ordinary provider completion lost its exact managed cleanup")
            try:
                response = self.artifacts.json(saved["artifact"])
                if response != saved.get("result"):
                    raise ValueError
                result = schema.model_validate(response)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict("Retained ordinary provider completion artifact or schema changed") from exc
        if require_retired_cleanup:
            # Normalization confirms and retires this process record before publication.
            if os.path.lexists(supervisor):
                raise StateConflict("Normalized ordinary completion still has a managed process record")
        else:
            self.sandbox.confirm_record(supervisor)
        return cfg, execution, identity, result, raw

    def _record_invocation(self,rid,key,stage,context,schema,result,workspace,source_before,identity,
                           invocation_config,execution,workspace_access,logical_operation,logical_context,logical_key,
                           *, replaying_review=False):
        from .coverage_rereview import normalization
        from .research_rereview import normalization as research_normalization

        invocation_key = "invocation/" + key
        writing = workspace_access is not None and workspace_access.mode == "candidate_write"
        publication = normalization(self, rid, key, result) or research_normalization(self, rid, key, result)
        artifact = self.artifacts.put(result.model_dump(mode="json"), stage)
        if publication is None:
            self.authority.record(rid, result, context, logical_operation or key)
            if isinstance(result, ReviewResult):
                issue_scope = PlanReviewRecovery(self).issue_scope(rid, logical_operation or key)
                IssueLedger(self.store, self.artifacts).record(rid, issue_scope, result, context,
                                                               **({"replaying": True} if replaying_review else {}))
        record = {"identity": identity, "result": result.model_dump(mode="json"), "artifact": artifact,
                  **({"logical_input": logical_key} if logical_key else {})}
        if workspace_access is not None:
            record["workspace_access"] = digest(workspace_access.model_dump())
            if workspace_access.candidate is not None and not writing:
                record["candidate_seal"] = workspace_access.candidate.seal
        if isinstance(self.agent, ProviderRouter):
            record["execution_protocol"] = ORDINARY_EXECUTION_PROTOCOL
            completion = self.store.get(rid, invocation_key)
            provider_result = self.store.get(rid, "provider-result/" + key)
            if (isinstance(completion, dict) and isinstance(provider_result, dict)
                    and completion.get("artifact") == artifact == provider_result.get("artifact")
                    and completion.get("attempt") == provider_result.get("attempt")
                    and all(isinstance(completion.get(field), str) and completion[field]
                            for field in ("attempt", "identity", "cleanup_record"))):
                if completion.get("provider"):
                    record["execution_provider"] = completion["provider"]
                # Engine and transport bind different input presentations. Keep the
                # exact durable transport receipt when publishing the Engine result.
                record["provider_receipt"] = {"version": 1, **{
                    field: completion[field] for field in ("attempt", "identity", "artifact", "cleanup_record")},
                    **({"incident_launch": completion["incident_launch"]} if "incident_launch" in completion else {}),
                    **({"review_inputs_hash": completion["review_inputs_hash"]} if "review_inputs_hash" in completion else {}),
                    **({"ordinary_transport": completion["ordinary_transport"]}
                       if "ordinary_transport" in completion else {})}
        updates = {invocation_key: record}
        if logical_operation and logical_operation != key:
            updates["invocation/" + logical_operation] = {**record, "recovered_from": key,
                "identity": invocation_identity(stage, logical_context, schema, workspace,
                                                invocation_config, source_before, execution)}
        if publication is not None or len(updates) > 1:
            self.store.checkpoints(rid, updates, **({"publication": publication} if publication is not None else {}))
        else:
            self.store.checkpoint(rid, invocation_key, record)
        self.store.event(rid, "artifact.created", {"stage": stage, "operation": logical_operation or key,
            **({"attempt_operation": key} if logical_operation and logical_operation != key else {}), "artifact": artifact})
        return result

    async def _questions(self, rid, key, questions, fingerprint, *, work=None, workspace_access=None):
        answers = []
        work = work or self.store.root / "worktrees" / rid / "integration"
        automatic = await self.decisions.clarify(rid, key, questions, fingerprint, work,
            **({"workspace_access": workspace_access} if workspace_access is not None else {})) if work.is_dir() else {}
        for index, question in enumerate(questions):
            prompt = question if isinstance(question, str) else question.prompt
            options = [] if isinstance(question, str) else question.options
            answer = automatic.get(index)
            if answer is None:
                answer = await self._ask(rid, f"{key}/{index}", prompt, fingerprint,
                                         choice_spec(options) if options else None)
            answers.append({"question": prompt, "answer": answer})
        return answers

    async def _approve_prototype(self, rid, work, fingerprint):
        content_hash = self._prototype_hash(work)
        directory = work / "design/prototypes"
        pages = sorted(directory.rglob("*.html"))
        if not pages:
            raise AA2Error("原型页面尚未准备好，不能请求审核")
        with PreviewServer(directory) as preview:
            links = []
            for page in pages:
                name = page.relative_to(directory).as_posix()
                label = "原型说明" if page.name == "review.html" else "界面预览"
                links.append(f"{label}（{name}）：{preview.url}{quote(name)}")
            prompt = ("等待用户审核原型\n原型已准备好，请在浏览器中查看：\n" + "\n".join(links)
                      + "\n通过后继续开发；不通过则填写修改意见，修改后重新审核。"
                      + "\n等待期间预览保持可用，后续开发暂不继续。")
            answer = await self._ask(rid, "prototype-approval", prompt, fingerprint,
                                     choice_spec(["通过，继续开发", "不通过，填写修改意见"], ["approve", "reject"]))
            if self._prototype_hash(work) != content_hash:
                raise StateConflict("原型在审核期间发生变化，已保留现场；请核对修改后再续跑")
            if answer not in {"approve", "通过", "批准"}:  # Includes saved legacy approvals.
                feedback = await self._ask(rid, "prototype-feedback", "请输入原型修改意见：", fingerprint)
                return feedback
        return None

    def _legacy_prototype(self, rid):
        pending = next((q for q in self.store.pending(rid) if q["key"] == "prototype"), None)
        if not pending:
            return None
        # Reuse the immutable candidate behind the old, premature question.
        for event in reversed(self.store.events(rid)):
            if event["kind"] == "artifact.created" and event["data"].get("operation") == "prototype":
                data = self.artifacts.json(event["data"]["artifact"])
                if digest(data) == pending["artifact_hash"]:
                    return DocumentResult.model_validate(data)
        return None

    async def _prototype_browser_report(self, rid, work, document, *, before_observation=None):
        await self._ensure_browser(rid, work)
        if before_observation:
            before_observation()
        fingerprint = self._prototype_hash(work)
        browser_identity = self.browser_check_version()
        results, error = [], ""
        failure_kind = None
        output = self.store.root / "visuals" / rid / "prototype" / identifier("check")
        try:
            with observe_activity(self.store, rid, "原型浏览器检查"):
                results = await inspect_prototype(work / "design/prototypes", output, document.browser_actions)
        except PrototypeBrowserError as exc:
            results, error = exc.results, str(exc)
            failure_kind = exc.failure_kind
        if self._prototype_hash(work) != fingerprint or self.browser_check_version() != browser_identity:
            raise StateConflict("原型或浏览器环境在检查期间被修改，需要重新检查")
        from .prototype_downloads import archive_downloads
        archive_downloads(results, self.artifacts, output, source_hash=fingerprint,
                          actions_hash=digest([a.model_dump() for a in document.browser_actions]),
                          browser_version=browser_identity, source_tree=tree_hash(work / "design/prototypes"))
        results = self._archive_visuals(results)
        report = {"version": self.browser_check_version(), "source_hash": fingerprint,
                  "actions_hash": digest([a.model_dump() for a in document.browser_actions]),
                  "results": results, "error": error}
        if failure_kind:
            report["failure_kind"] = failure_kind
        from .candidate_workspace import current_execution
        execution = current_execution()
        if execution is not None and Path(execution.candidate.source) == work:
            self.authoring.candidates.verify_seal(execution.candidate, execution.seal)
            report.update(candidate=execution.candidate.model_dump(), execution_binding=digest(execution.model_dump()))
        artifact = self.artifacts.put(report, "prototype-browser")
        self.store.event(rid, "artifact.created", {"stage": "prototype", "operation": "prototype-browser", "artifact": artifact})
        # Keep the report across prototype replans, so the next proposal gets actual failures.
        if failure_kind in PROTOTYPE_BROWSER_INTERRUPTED:
            startup = failure_kind == "browser_startup"
            boundary = HumanIntervention(HumanRequirement(kind="external_input",
                reason=("原型检查未能启动 Chromium。" if startup else
                        PROTOTYPE_BROWSER_INTERRUPTED[failure_kind] + "。"),
                action=("核对本项目浏览器缓存、控制器依赖及保留的启动错误。" if startup else
                        "查看保存的检查记录，查明并处理故障。如仍有权限拒绝，请暂停。"),
                resume_condition=("处理实际启动前提后，重新检查同一份原型。" if startup else
                                  "确认原因并处理后，重新检查同一份原型。"),
                evidence_refs=["prototype_browser_report"],
                evidence={"authority": "controller_browser_startup" if startup else "controller_browser_observation",
                          "report": artifact}),
                reason_code="prototype_browser_startup_failed" if startup else "prototype_browser_observation_failed",
                phase="prototype")
            requirement = boundary.requirement.model_dump()
            history = {} if startup else {"recovery/prototype-browser-observation/" + artifact["hash"]: artifact}
            self.store.checkpoints(rid, {**history, "prototype_browser_report": artifact, "environment/prerequisite-wait": {
                "version": 1, "reason_code": boundary.reason_code, "phase": boundary.phase, "requirement": requirement,
                "identity": digest([boundary.reason_code, boundary.phase, requirement])}})
            raise boundary
        self.store.checkpoint(rid, "prototype_browser_report", artifact)
        self._replan_evidence(rid, "prototype-browser", browser_criteria(document.browser_actions, results, failure_kind=failure_kind),
                              source_hash=fingerprint)
        return report

    @staticmethod
    def _require_prototype_browser_result(report):
        if report["error"]:
            if report.get("failure_kind") in PROTOTYPE_BROWSER_INTERRUPTED:
                raise StateConflict("原型浏览器检查尚未恢复，请核对已保存的检查记录。", phase="prototype")
            raise Replan("prototype", report["error"], diagnostic=report.get("failure_kind"))

    async def _record_prototype_approval(self, rid, work, document, review, visuals, *, defer_human=False):
        actions = [action.model_dump() for action in document.browser_actions]
        identity = prototype_identity(work, actions)
        evidence = {**identity, "review": review, "visuals": visuals, "browser_version": self.browser_check_version()}
        if not self.approvals.automation_current(evidence, identity, actions, self.browser_check_version(), expected_routes=self.approvals.routes(work, actions),
                review_inputs=self.approvals.review_inputs(rid, work, actions, visuals)):
            raise Replan("prototype", "原型审批缺少完整浏览器证据或独立审查，需要重新核验")
        if defer_human:
            return None  # Comparison readiness is not human consent or published approval.
        admission = prototype_admission.resolve(self.store, self.artifacts, rid, work=work, actions=actions)
        if admission:
            human = admission[1]["origin"]["checkpoint"]["human"]
            updates = self.approvals.publication(rid, work, actions, human, review, visuals, self.browser_check_version())
            prototype_admission.publish(self.store, rid, admission, updates)
            return self.approvals.context(updates["prototype_approval"], actions=actions)
        human = self.approvals.human(rid, work, actions)
        if not human:
            feedback = await self._approve_prototype(rid, work, identity["identity"])
            if feedback is not None:
                raise Replan("prototype", feedback, diagnostic="prototype_user_feedback")
            human = self.approvals.human(rid, work, actions)
        record = self.approvals.publish(rid, work, actions, human, review, visuals, self.browser_check_version())
        return self.approvals.context(record, actions=actions)

    def _require_cached_prototype_approval(self, rid, work, actions):
        current = self.approvals.current(rid, work, actions, self.browser_check_version())
        if not current:
            raise prototype_admission.Blocked("Cached prototype browser evidence or review is no longer current")
        return current

    async def _ensure_prototype_approval(self, rid, work, prototype=None):
        """Restore the real gate for cached stages as well as freshly generated ones."""
        data = prototype if prototype is not None else self.store.get(rid, "prototype")
        if not data:
            raise Replan("prototype", "Frontend development requires a verified prototype and explicit human approval")
        from .models import parse_document
        document = parse_document(data)
        actions = [action.model_dump() for action in document.browser_actions]
        admission = prototype_admission.resolve(self.store, self.artifacts, rid, work=work, actions=actions)
        if admission:
            if data != admission[2]:
                raise prototype_admission.Blocked("Admitted prototype candidate changed before the gate")
            if admission[3]:
                current = self._require_cached_prototype_approval(rid, work, actions)
                return self.approvals.context(current, actions=actions)
            return await self._review_admitted_prototype(rid, work, document, admission)
        candidate_access = None
        if data.get("output_protocol") == "workspace-files-v1":
            from .candidate_prototype import CandidatePrototype
            from .candidate_workspace import WorkspaceAccess, current_execution, execution_scope
            ref = CandidatePrototype(self).accepted_source(rid, work, data)
            active = current_execution()
            if active is None or active.candidate != ref:
                binding = self.authoring.candidates.execution_binding(ref, [])
                with execution_scope(binding, self.authoring.candidates):
                    result = await self._ensure_prototype_approval(rid, Path(ref.source), data)
                self.authoring.candidates.verify_seal(ref, ref.seal)
                return result
            candidate_access = WorkspaceAccess(mode="read_only", purpose="prototype_review", candidate=ref, input_seal=ref.seal)
        if self.environments.shared.enabled:
            await self._ensure_browser(rid, work)
        binding = prototype_identity(work, actions)
        current = self.approvals.current(rid, work, actions, self.browser_check_version())
        if current:
            # Also attach provenance to modern receipts created before this version.
            return await self._record_prototype_approval(rid, work, document, current["review"], current["visuals"])
        previous = self.store.get(rid, "prototype_approval", {})
        verification_key = "candidate/prototype-approval-checks/" + digest([
            binding["identity"], self.store.get(rid, "clarify", {}), self.browser_check_version()])
        checked = self.store.get(rid, verification_key, {})
        if self.approvals.automation_current(checked, binding, actions, self.browser_check_version(), expected_routes=self.approvals.routes(work, actions),
                review_inputs=self.approvals.review_inputs(rid, work, actions, checked.get("visuals", []))):
            previous = checked
        if self.approvals.automation_current(previous, binding, actions, self.browser_check_version(), expected_routes=self.approvals.routes(work, actions),
                review_inputs=self.approvals.review_inputs(rid, work, actions, previous.get("visuals", []))):
            review, visuals = previous["review"], previous["visuals"]
        else:
            retained = self.store.get(rid, "prototype_browser_report")
            report = self.artifacts.json(retained) if retained else None
            if not self.approvals.browser_report_current(report, binding, actions, self.browser_check_version(),
                    expected_routes=self.approvals.routes(work, actions)):
                report = await self._prototype_browser_report(rid, work, document)
            self._require_prototype_browser_result(report)
            visuals = report["results"]
            review = (await self._invoke("review", {"review_kind": "prototype", "prototype": data,
                "specification": self.store.get(rid, "clarify", {}), "browser_evidence": visuals,
                "controller_browser_report": report,
                "project": self.contexts.build(work)}, ReviewResult, work, rid,
                "prototype-approval-review/" + binding["identity"], fresh=True,
                interactive_retry=candidate_access is None, workspace_access=candidate_access)).model_dump()
            if not review["approved"]:
                self._prototype_rejection(review)
            self.store.checkpoint(rid, verification_key, {**binding, "review": review, "visuals": visuals,
                                                         "browser_version": self.browser_check_version()})
        if prototype_identity(work, actions) != binding:
            raise StateConflict("原型在审批复核期间发生变化，已保留现场")
        return await self._record_prototype_approval(rid, work, document, review, visuals)

    async def _review_admitted_prototype(self, rid, work, document, admission):
        from .candidate_workspace import WorkspaceAccess
        from .ordinary_provider_ticket import prototype_review_source

        try:
            ref, report = await prototype_admission.observe(self, rid, work, document, admission)
            review_work = Path(ref.source)
            context = {"review_kind": "prototype", "prototype": admission[2],
                       "specification": self.store.get(rid, "clarify"), "browser_evidence": report["results"],
                       "controller_browser_report": report, "project": self.contexts.build(review_work)}
            operation = prototype_admission.review_operation(admission[0])
            producer = self.store.get(rid, prototype_admission.REVIEW_SOURCE)
            with prototype_review_source(self.store, ref, producer, context, operation=operation):
                review = await self._invoke("review", context, ReviewResult, review_work, rid, operation, fresh=True,
                    interactive_retry=False, workspace_access=WorkspaceAccess(mode="read_only", purpose="prototype_review",
                                                                             candidate=ref, input_seal=ref.seal))
            self.authoring.candidates.verify_seal(ref, ref.seal)
            if not review.approved:
                self._prototype_rejection(review)
            return await self._record_prototype_approval(rid, work, document, review.model_dump(), report["results"])
        except prototype_admission.Blocked:
            raise
        except (AA2Error, OSError, ValueError, KeyError) as exc:
            raise prototype_admission.Blocked(str(exc)) from exc

    def _task_approval_context(self, rid, work, context):
        if not (context.get("specification", {}).get("frontend") or self.store.get(rid, "clarify", {}).get("frontend")):
            return {}
        prototype = self.store.get(rid, "prototype")
        record = (self.approvals.current(rid, work, prototype.get("browser_actions", []), self.browser_check_version())
                  if prototype else None)
        if not record:
            raise ApprovalBoundary("当前任务缺少与原型内容及交互动作匹配的人工审批证据，已暂停派发")
        return {"prototype_approval": self.approvals.context(record, actions=prototype.get("browser_actions", []))}

    def _task_design_context(self, rid, work, *, db=None):
        receipt = DesignDocuments(self).context(rid, work, db=db)
        pending = self.store.get(rid, "candidate/design", {})
        if (self.store.get(rid, "design") and "review_documents" in pending
                and receipt["status"] != "approved"):
            raise StateConflict("Architecture documents or their review receipt changed; preserve the task candidate")
        return {"design_review": receipt}

    async def _prepare_prototype(self, rid, work, specification, assessment, context, original, *,
                                 defer_human=False, frozen_design_candidates=None):
        pending = self.store.get(rid, "prototype/pending", {})
        retained = self.store.get(rid, "invocation/prototype", {}).get("result")
        successor = self.store.get(rid, "prototype/legacy-successor")
        if successor and not pending:
            if successor["inputs"] != digest([str(work), tree_hash(work), assessment, original, self.authority.identity(rid)]):
                raise StateConflict("Legacy prototype successor inputs changed; preserve its original transition")
            from .candidate_prototype import CandidatePrototype
            return await CandidatePrototype(self).prepare(rid, work, specification, assessment, successor["context"], original,
                defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
        if (pending.get("output_protocol") == "workspace-files-v1"
                or not pending and not retained and self._legacy_prototype(rid) is None):
            from .candidate_prototype import CandidatePrototype
            return await CandidatePrototype(self).prepare(rid, work, specification, assessment, context, original,
                defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
        key = "prototype/pending"
        identity = digest([assessment, self.store.get(rid, "baseline"), self.store.get(rid, "replan_feedback")])
        pending = self.store.get(rid, key, {})
        report_ref = self.store.get(rid, "prototype_browser_report")
        if report_ref:
            context["controller_browser_report"] = self.artifacts.json(report_ref)
        if pending and pending["identity"] != identity:
            def legacy_defaults(value, fields):
                if isinstance(value, dict):
                    return {k: legacy_defaults(v, fields) for k, v in value.items()
                            if not (k in fields and v == [] and "argv" in value)}
                if isinstance(value, list):
                    return [legacy_defaults(v, fields) for v in value]
                return value
            legacy_identities = {digest([legacy_defaults(assessment, fields), self.store.get(rid, "baseline"),
                                         self.store.get(rid, "replan_feedback")])
                                 for fields in ({"outputs"}, {"inputs", "outputs"})}
            if pending["identity"] in legacy_identities:
                pending.update(legacy_identity=pending["identity"], identity=identity)
                self.store.checkpoint(rid, key, pending)
            else:
                # Preserve the old record as evidence, but do not apply a candidate for different inputs.
                self.artifacts.put(pending, "prototype-recovery")
                pending = {}
        if not pending:
            document = self._legacy_prototype(rid)
            new_protocol = document is None
            if (work / "DESIGN.md").is_file():
                context["design_baseline"] = (work / "DESIGN.md").read_text()
            else:
                with observe_activity(self.store, rid, "准备原型设计参考"):
                    context["design_candidates"] = (frozen_design_candidates if frozen_design_candidates is not None else
                        await DesignCatalog.project_candidates(self.environments.shared, self.resources, self.sandbox, rid, original))
            if document is None:
                # A new candidate has complete current inputs; do not accumulate
                # prior rounds in the native session. Saved invocation/pending
                # receipts still resume without redispatching their response.
                document = await self._invoke("prototype", context, DocumentResult, work, rid, "prototype", fresh=True,
                                              _persisted_only=True)
            pending = {"identity": identity, "document": document.model_dump(),
                       "design_candidates": context.get("design_candidates", []),
                       "ui_design_version": 1 if new_protocol else 0,
                       "question_refresh_version": PROTOTYPE_BROWSER_VERSION}
            self.store.checkpoint(rid, key, pending)
        document = DocumentResult.model_validate(pending["document"])
        # Re-evaluate legacy unanswered questions with real controller evidence.
        # No candidate changes are applied before resolving genuine user decisions.
        if (pending.get("question_refresh_version", 0) < PROTOTYPE_BROWSER_VERSION
                and not document.files and document.browser_actions and "prepared" not in pending
                and any(q["key"].startswith("prototype-clarification/") for q in self.store.pending(rid))):
            context["controller_browser_report"] = await self._prototype_browser_report(rid, work, document)
            context["previous_prototype"] = document.model_dump()
            with self.store.connect() as db:
                context["prototype_answer"] = [dict(row) for row in db.execute(
                    "SELECT prompt AS question,answer FROM questions WHERE run_id=? "
                    "AND key LIKE 'prototype-clarification/%' AND artifact_hash=? AND answer IS NOT NULL",
                    (rid, digest(document.model_dump())))]
            context["controller_feedback"] = (
                "The controller browser executor has been repaired. Its actual report is attached. "
                "Resolve internal evidence requests from that report; do not ask the user to supply controller logs. "
                "Preserve genuine product questions and all existing acceptance obligations.")
            return await self._prototype_legacy_successor(rid, work, specification, assessment, context, original, pending,
                refresh_hash=digest(document.model_dump()),
                defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
        if pending.get("refreshed_question_hash"):
            for question in self.store.pending(rid):
                if (question["key"].startswith("prototype-clarification/")
                        and question["artifact_hash"] == pending["refreshed_question_hash"]):
                    self.store.supersede_questions(rid, question["key"])
        if pending["design_candidates"]:
            context["design_candidates"] = pending["design_candidates"]
        self.store.supersede_questions(rid, "prototype")
        for correction in range(2):
            genuine = [q for q in document.questions if not is_prototype_approval(q)]
            premature = len(genuine) != len(document.questions)
            if genuine:
                context["prototype_answer"] = await self._questions(rid, "prototype-clarification", genuine, digest(document.model_dump()))
            elif not premature or document.files:
                break
            else:
                context["controller_feedback"] = "Generate prototype files now. Human approval is requested by the controller after files, checks and preview exist. Do not ask for it in questions."
            context["previous_prototype"] = document.model_dump()
            return await self._prototype_legacy_successor(rid, work, specification, assessment, context, original, pending,
                defer_human=defer_human, frozen_design_candidates=frozen_design_candidates)
        else:
            raise AA2Error("原型尚有未解决的问题，未进入人工审核")
        document = document.model_copy(update={"questions": []})
        if "prepared" not in pending:
            self._replan_contract(rid, "prototype_scope", False)
            design = UIDesign(self.store, self.artifacts)
            retained = design.sources(rid)
            prior_sources = {row["url"]: row for row in (retained or {}).get("sources", [])}
            candidates = {item["url"] for item in pending["design_candidates"]}
            selected = [source for source in document.sources if source.url in candidates | set(prior_sources)]
            if candidates and not selected:
                raise Replan("prototype", "Cite the chosen pinned DESIGN.md candidate URL in sources before producing a new design")
            selections = [row.model_dump() for row in document.design_selection]
            if pending.get("ui_design_version") and selected and (
                    len({row["url"] for row in selections}) != len(selections)
                    or {row["url"] for row in selections} != {row.url for row in selected}):
                raise Replan("prototype", design_selection_feedback(
                    {row.url for row in selected}, selections, candidates))
            fresh_sources = [row for row in selected if row.url not in prior_sources]
            acquired = await self._research_service(rid).verify(fresh_sources) if fresh_sources else []
            by_url = {**prior_sources, **{row["url"]: row for row in acquired}}
            retrieved = ([{**by_url[row.url], **row.model_dump()} for row in selected]
                         if selected else list(prior_sources.values()))
            if retrieved:
                record = design.retain(rid, retrieved, selections=selections,
                    origin={"prototype_candidate": digest(document.model_dump()),
                            "brief": self.store.get(rid, "ui_design/brief")})
                retrieved = record["sources"]
            prior_pages = git(work, "ls-tree", "-r", "--name-only", self.store.get(rid, "baseline"), "--", "design/prototypes")
            scopes = specification.prototype_paths
            if not scopes and not prior_pages:
                scopes = ["design/prototypes", "DESIGN.md"]
            if prior_pages and document.files and not scopes:
                raise Replan("clarify", "Existing prototypes require explicit prototype_paths; preserve unrelated designs")
            if any(not (p == "DESIGN.md" or p.startswith("design/prototypes/")) for p in specification.prototype_paths):
                raise Replan("clarify", "prototype_paths must refer only to prototype pages or DESIGN.md")
            if specification.visual_brief and specification.visual_brief.design_update == "required":
                if "DESIGN.md" not in scopes:
                    raise Replan("clarify", "Required DESIGN.md synchronization needs formal prototype_paths revision")
                from .prototype_design import PrototypeDesign
                if (not any(change.path == "DESIGN.md" for change in document.files)
                        and not PrototypeDesign(self).synchronized(rid, work, assessment)):
                    raise Replan("prototype", "Synchronize DESIGN.md with the accepted visual brief in the structured proposal")
            try:
                files, prepared = await self.patch_repair.prepare(rid, work, document.files, scopes,
                    stage="prototype", context=context, operation=f"prototype/{identity}", contracts=True)
            except (PolicyViolation, PatchRepairExhausted) as exc:
                raise Replan("prototype", str(exc)) from exc
            document = document.model_copy(update={"files": files})
            pending.update(document=document.model_dump(), retrieved=retrieved, prepared=prepared)
            self.store.checkpoint(rid, key, pending)
        if not pending.get("retrieved"):
            retained = UIDesign(self.store, self.artifacts).sources(rid)
            if retained:
                pending["retrieved"] = retained["sources"]
                self.store.checkpoint(rid, key, pending)
        if "fingerprint" not in pending:
            try:
                validate_stage_writes("prototype", pending["prepared"], specification.prototype_paths or ["design/prototypes", "DESIGN.md"])
            except PolicyViolation as exc:
                # A rejected saved proposal cannot hide concurrent file drift.
                validate_prepared(work, pending["prepared"])
                self._replan_contract(rid, "prototype_scope", False)
                raise Replan("prototype", str(exc)) from exc
            # A saved HTML-only preparation cannot hide DESIGN drift while
            # paused. Recheck application continuity before applying that batch.
            if (specification.visual_brief and specification.visual_brief.design_update == "required"
                    and not any(row["path"] == "DESIGN.md" for row in pending["prepared"])):
                from .prototype_design import PrototypeDesign
                if ("DESIGN.md" not in (specification.prototype_paths or ["design/prototypes", "DESIGN.md"])
                        or not PrototypeDesign(self).synchronized(rid, work, assessment)):
                    validate_prepared(work, pending["prepared"])
                    raise Replan("prototype", "Synchronize DESIGN.md with the accepted visual brief in the structured proposal")
            # Actual file drift or permission failures must still block application.
            apply_prepared(work, pending["prepared"])
            pending["fingerprint"] = self._prototype_hash(work)
            from .prototype_design import PrototypeDesign
            PrototypeDesign(self).record_application(rid, work, assessment, pending)
            self.store.checkpoint(rid, key, pending)
        self._replan_contract(rid, "prototype_scope", True)
        fingerprint = self._prototype_hash(work)
        legacy_fingerprint = digest([legacy_tree_hash(work / "design/prototypes"),
                                    (work / "DESIGN.md").read_text() if (work / "DESIGN.md").exists() else ""])
        if pending["fingerprint"] == legacy_fingerprint:
            pending["legacy_fingerprint"] = legacy_fingerprint
            pending["fingerprint"] = fingerprint
            pending.pop("browser_version", None)
            self.store.checkpoint(rid, key, pending)
        if fingerprint != pending["fingerprint"]:
            raise StateConflict("待审核原型已被修改，已保留现场；请核对修改后再续跑")
        from .prototype_recheck import refresh_controller_download_gap
        await refresh_controller_download_gap(self, rid, work, document, pending)
        if "visuals" in pending and pending.get("browser_version") != self.browser_check_version():
            self.artifacts.put(pending, "prototype-recovery")
            pending.pop("visuals")
            pending.pop("review", None)
            self.store.invalidate(rid, ["invocation/prototype-review"])
            self.store.checkpoint(rid, key, pending)
        if "visuals" not in pending:
            report = await self._prototype_browser_report(rid, work, document)
            self._require_prototype_browser_result(report)
            pending["visuals"] = report["results"]
            pending["browser_version"] = self.browser_check_version()
            self.store.checkpoint(rid, key, pending)
        if self._prototype_hash(work) != fingerprint:
            raise StateConflict("原型在检查期间被修改，需要重新检查")
        pending["visuals"] = self._archive_visuals(pending["visuals"])
        self._replan_evidence(rid, "prototype-browser", browser_criteria(document.browser_actions, pending["visuals"]),
                              source_hash=fingerprint)
        basis, source = self.approvals.review_inputs(rid, work, document.model_dump()["browser_actions"], pending["visuals"])
        if "review" in pending and not review_valid(pending["review"], basis, source):
            self.approvals.archive_review(rid, pending)
            pending.pop("review")
            self.store.checkpoint(rid, key, pending)
        if "review" not in pending:
            refresh = pending.get("download_capture_refresh")
            download_history = ({"controller_prototype_download_reobservation": {
                "profile_hash": refresh["profile_hash"],
                "previous": {"artifact": refresh["previous"], "required_read": True},
                "instruction": "Compare every previous unresolved finding with the actual new observations. "
                               "The old review is rejected history, not approval; file capability alone does not "
                               "resolve UI defects, missing downloads or any other acceptance obligation."}} if refresh else {})
            review = await self._invoke("review", {"specification": assessment, "prototype": document.model_dump(),
                "review_kind": "prototype", "design_evidence": pending["retrieved"], "browser_evidence": pending["visuals"],
                **download_history, "project": self.contexts.build(work)}, ReviewResult, work, rid, "prototype-review", fresh=True)
            if not review.approved:
                self._prototype_rejection(review)
            pending["review"] = review.model_dump()
            self.store.checkpoint(rid, key, pending)
        if self._prototype_hash(work) != fingerprint:
            raise StateConflict("原型在检查期间被修改，需要重新检查")
        if defer_human:
            await self._record_prototype_approval(rid, work, document, pending["review"], pending["visuals"], defer_human=True)
        else:
            context["prototype_approval"] = await self._record_prototype_approval(
                rid, work, document, pending["review"], pending["visuals"])
        return document, pending["retrieved"]

    async def _prototype_legacy_successor(self, rid, work, specification, assessment, context, original, pending, *,
                                          refresh_hash=None, **options):
        """Retain old wire evidence; a new logical author uses only the candidate API."""
        from .candidate_prototype import CandidatePrototype
        self.store.checkpoints(rid, {"candidate/prototype-legacy/" + digest(pending): pending,
            "prototype/legacy-successor": {"version": 1, "previous": digest(pending), "context": context,
                "refresh_hash": refresh_hash,
                "inputs": digest([str(work), tree_hash(work), assessment, original, self.authority.identity(rid)])}})
        self.store.invalidate(rid, ["prototype/pending"])
        return await CandidatePrototype(self).prepare(rid, work, specification, assessment, context, original, **options)

    async def _execute(self, rid, *, stop_after=None):
        from . import coverage_rereview

        admission = prototype_admission.resolve(self.store, self.artifacts, rid)
        if self.store.run(rid)["status"] == "SUCCEEDED":
            self.resources.finish_delivery(rid)
            return self.store.run(rid)
        if self.store.get(rid, "delivery/journal"):
            if stop_after:
                reason = "requested_stage_boundary_unavailable" if stop_after == "prototype" else "requested_stage_boundary"
                self.store.update(rid, status="PAUSED", pause_reason=reason)
                return self.store.run(rid)
            journal = self.store.get(rid, "delivery/journal")
            from .delivery_design_reentry import resume_final_adoption
            if await resume_final_adoption(self, rid, journal):
                journal = self.store.get(rid, "delivery/journal")
            if (journal.get("plan") or {}).get("preview"):
                try:
                    await self._ensure_prototype_approval(rid, Path(journal["work"]))
                except Replan as exc:
                    raise ApprovalBoundary(f"交付原型审批未通过，已保留交付现场：{exc.reason}") from exc
            await self.authority.reaudit_delivery(rid, journal)
            return await self.delivery.finish(rid)
        run = self.store.run(rid)
        from .codex_project_scope import active as first_codex_project
        first_project = first_codex_project(self.store,rid)
        raw = self.store.get(rid, "capture")
        if not raw:
            raw = await capture(run["data"]["source"], self.artifacts)
            self.store.checkpoint(rid, "capture", raw)
        if not self.store.get(rid, "baseline"):
            self.workspaces.initialize()
            target = run["data"].get("target_branch") or self.config.load().delivery.target_branch
            if not target:
                choices = self.workspaces.target_candidates()
                if len(choices) == 1:
                    target = choices[0]
                else:
                    target = (await self._ask(rid, "delivery-target", "请选择交付目标分支：", digest(choices),
                                             choice_spec(choices))).strip()
                    if target not in choices:
                        raise AA2Error("请选择已存在的本地分支，或在 delivery.target_branch 中明确配置")
                self.config.select_target(target)
            self.store.update(rid, target_branch=target)
            from .skill_startup import initialize
            initialize(self, rid, target)
        base = self.store.get(rid, "baseline")
        work = self.workspaces.allocate(rid, "integration", base)
        self.resources.register(work, "worktree", rid)
        if first_project and ProjectProfile.detect(work,self.config.load().project_profile).has_frontend:
            raise PolicyViolation("First isolated Codex project does not include UI work")
        if self.store.get(rid, "plan_revision/pending-handoff") and not stop_after:
            materialize_plan(self.store, rid, work, parse_plan(self.store.get(rid, "plan")))
        reuse = self.store.get(rid, "candidate/readme") or {}
        if not admission and reuse.get("spec", {}).get("purpose") == "reuse_verification" and not stop_after:
            return await self._finish_no_changes(rid, work, reuse["input"]["coverage_evidence"])
        source_hash = tree_hash(work)
        original = self.artifacts.read(raw["artifact"])
        raw_hash = raw["artifact"]["hash"]
        from .contract_reentry import ACTIVE as CONTRACT_REENTRY
        from .contract_reentry import author_context as contract_reentry_context
        self.store.ensure_contract_reentry(rid)
        rebuilding = bool(self.store.get(rid, CONTRACT_REENTRY))
        from .contract_reentry import needs_clarification
        if self.store.get(rid, "clarify") and needs_clarification(lambda key: self.store.get(rid, key)):
            raise Replan("clarify", "Reconcile the retained accepted specification versions through joint "
                "source-bound preservation review before rebuilding the plan; do not infer historical withdrawals.")
        history = []
        for previous in self.store.successful():
            if previous["id"] == rid:
                continue
            assessment = self.store.get(previous["id"], "clarify")
            previous_raw = self.store.get(previous["id"], "capture")
            if assessment:
                history.append({"run": previous["id"], "specification": assessment,
                                "research": self.store.get(previous["id"], "provider_research", {}),
                                "delivery": previous["data"].get("delivery_commit", "")})
            # Only a byte-identical input AND verified current source/lockfiles can take the fast path.
            if (not admission and not rebuilding and not self.store.get(rid, "recovery/implementation_pending") and previous_raw and previous_raw["hash"] == raw["hash"]
                    and previous["data"].get("verified_source_hash") == source_hash and not previous["data"].get("external_dependencies")):
                self.store.checkpoint(rid, "clarify", assessment)
                if stop_after:
                    reason = "prototype_not_applicable" if stop_after == "prototype" else "requested_stage_boundary"
                    self.store.update(rid, status="PAUSED", pause_reason=reason)
                    return self.store.run(rid)
                return await self._finish_no_changes(rid, work, previous["id"])
        context = {**self.store.get(rid, "clarify_context", {}), "raw_requirements": original,
                   "context_files": [str(self.artifacts.root / raw_hash[:2] / raw_hash)],
                   "raw_requirements_truncated": False, "history": history,
                   "project": self.contexts.build(work), "feedback": self.store.get(rid, "replan_feedback", {})}
        context.update(contract_reentry_context(lambda key: self.store.get(rid, key)))
        assessment = self.store.get(rid, "clarify")
        if not assessment:
            from .clarification_reentry import ClarificationReentry
            reentry = ClarificationReentry(self)
            context.pop("controller_reentry", None)
            retained = reentry.context(rid, work)
            if retained.get("status") == "verified_reentry":
                context["controller_reentry"] = retained
            from .intake_contract import VERSION as PRODUCT_CONTRACT
            from .repair_history import resume_intake_feedback
            context["submitted_answers"] = self.store.submitted_answers(rid)
            await resume_intake_feedback(self, rid, context)
            product_edits = 0
            for turn in count():
                if turn - product_edits >= 20:
                    raise Replan("clarify", "Clarification batch ended without accepted coverage. "
                                 "Assess the persisted answers and review findings before another attempt.")
                # Replans may originate after prototype/design answers, outside this
                # loop. Reload bound external answers rather than trusting summaries
                # or a persisted snapshot; automatic decisions are not requirements.
                context["submitted_answers"] = self.store.submitted_answers(rid)
                result = await reentry.refresh(rid, work, context) if turn == 0 else None
                if result is None:
                    result = await self._candidate_intake(rid, work, context)
                if first_project and (result.questions or result.frontend or result.ui_changes):
                    raise PolicyViolation("First isolated Codex project requires complete non-UI requirements")
                if result.questions:
                    if getattr(result, "output_protocol", None) == "workspace-files-v1":
                        self._require_intake_binding(rid, self.store.get(rid, "candidate/clarify"))
                    question_key = reentry.question_prefix if turn == 0 and reentry.question_prefix else f"clarify/{turn}"
                    response = await self._questions(rid, question_key, result.questions, digest(result.model_dump()))
                    if getattr(result, "output_protocol", None) == "workspace-files-v1":
                        pending = self.store.get(rid, "candidate/clarify")
                        self.store.checkpoint(rid, "candidate/clarify", {**pending, "phase": "answered"})
                    else:
                        legacy = self.store.get(rid, "invocation/clarify", {})
                        self.store.checkpoint(rid, "candidate/clarify-legacy-consumed/" + digest(legacy),
                            {"invocation": legacy, "answers": self.store.submitted_answers(rid)})
                    context.setdefault("decisions", []).append(response)
                    self.store.checkpoint(rid, "clarify_context", context)
                    continue
                if not result.requirements:
                    self.store.checkpoint(rid, "clarify_context", {**context,
                        "controller_feedback": "Requirements assessment returned no acceptance criteria"})
                    raise Replan("clarify", "Restore the original request's acceptance criteria before assessing coverage")
                if ProjectProfile.detect(work, self.config.load().project_profile).has_frontend:
                    result.frontend = True
                if first_project and (not any(row.status=="changed" for row in result.coverage)
                        or any(row.status=="unknown" for row in result.coverage)):
                    raise PolicyViolation("First isolated Codex project requires an identified implementation change")
                review = (await self._candidate_intake_review(rid, result, context, turn)
                          if getattr(result, "output_protocol", None) == "workspace-files-v1" else
                          await self._invoke("coverage_review", {**context, "assessment": result.model_dump()},
                                            ReviewResult, work, rid, f"coverage-review/{turn}", fresh=True))
                if not review.approved:
                    context["review_feedback"] = review.model_dump()
                    pending = self.store.get(rid, "candidate/clarify") or {}
                    if recovery := coverage_rereview.active_for_intake(self.store, rid, pending):
                        try:
                            self.authority.route_dispute(rid, review, publication=coverage_rereview.finish(
                                self, rid, pending, review, recovery, "disputed"))
                        except Replan:
                            pass  # The dispute and its ordinary replan were published together.
                        else:
                            self.store.checkpoints(rid, {"clarify_context": context},
                                publication=coverage_rereview.finish(self, rid, pending, review, recovery, "rejected"))
                        raise coverage_rereview.Paused("The coverage re-review findings were recorded for normal clarification recovery.")
                    if first_project:
                        self.store.checkpoint(rid, "clarify_context", context)
                        raise PolicyViolation("Independent coverage rejected the first isolated Codex project")
                    from .repair_history import intake_feedback
                    await intake_feedback(self, rid, pending, review.model_dump(), context)
                    # Product edits have their own receipt-bound convergence rule.
                    # Count questions and legacy iterations against their original batch only.
                    repair = context.get("repair_assessment") or {}
                    if (repair.get("version") == PRODUCT_CONTRACT and repair.get("progress", {}).get("mode")
                            and repair.get("review") == digest(review.model_dump())):
                        product_edits += 1
                    continue
                assessment = result.model_dump()
                brief_updates = UIDesign(self.store, self.artifacts).brief_updates(
                    rid, assessment, prototype_context(self, rid)["prototype_requirement_source"])
                accepted_updates = {"clarify": assessment, **brief_updates,
                    **self.authority.acceptance(rid, "clarify", assessment, review)}
                if getattr(result, "output_protocol", None) == "workspace-files-v1":
                    self._publish_intake(rid, result, review, accepted_updates, rebuilding=rebuilding)
                elif rebuilding:
                    self.authority.commit(rid, "clarify", assessment, review, accepted_updates, work)
                else:
                    self.store.checkpoints(rid, accepted_updates)
                context.update(contract_reentry_context(lambda key: self.store.get(rid, key)))
                break
        result = parse_intake(assessment)
        if getattr(result, "output_protocol", None) == "workspace-files-v1":
            pending = self.store.get(rid, "candidate/clarify", {})
            current = self.authority.identity(rid)
            if pending.get("metadata") != assessment or not self.authority.accepted(rid, "clarify", assessment):
                raise StateConflict("Clarification metadata lacks its exact accepted candidate and review")
            if any(pending.get("authority_sources", {}).get(key) != current[key]
                   for key in ("capture", "clarify_context", "authority/submitted-answers")):
                raise Replan("clarify", "Reconcile the changed original input or submitted answers through a new bound specification review")
        if not rebuilding and ProjectProfile.detect(work, self.config.load().project_profile).has_frontend:
            result.frontend = True
            assessment = result.model_dump()
            self.store.checkpoint(rid, "clarify", assessment)
        if result.frontend and result.ui_changes and result.visual_brief is None and not self.store.get(rid, "prototype"):
            raise Replan("clarify", "Prepare a source-bound visual_brief and any required DESIGN.md scope revision "
                         "before changing this legacy UI; preserve its original answers, approval history and counters")
        if result.visual_brief:
            try:
                UIDesign(self.store, self.artifacts).brief(
                    rid, assessment, prototype_context(self, rid)["prototype_requirement_source"])
            except VisualBriefStale as exc:
                raise Replan("clarify", str(exc)) from exc
        all_satisfied, problems = validate_coverage(result, work)
        if first_project and (all_satisfied or any(row.status=="unknown" for row in result.coverage)):
            raise PolicyViolation("First isolated Codex project requires an identified implementation change")
        self._replan_contract(rid, "coverage", not problems and all(c.status != "unknown" for c in result.coverage))
        if problems:
            raise Replan("clarify", "; ".join(problems))
        if any(c.status == "unknown" for c in result.coverage):
            if not context["project"]["inventory"]:
                self.store.checkpoint(rid, "recovery/coverage-contract/" + digest(assessment), assessment)
                raise Replan("clarify", "Controller inventory confirms an empty workspace. New requirements are changed/unmet, not unknown existing behaviour. "
                             "Do not attempt future product tests before implementation; verification here must inspect existing code only.")
            if result.verification:
                try:
                    verification_commands(result.verification, work)
                except AA2Error as exc:
                    self.store.checkpoint(rid, "recovery/coverage-contract/" + digest(assessment), assessment)
                    raise Replan("clarify", "Invalid existing-coverage verification contract: " + str(exc)) from exc
                if getattr(result, "output_protocol", None) == "workspace-files-v1":
                    evidence = self._intake_checks(rid, result.verification)
                else:
                    environment = await self._environment(work, rid)
                    evidence = await self._run_checks(rid, result.verification, work, environment)
                if getattr(result, "output_protocol", None) != "workspace-files-v1":
                    self._replan_checks(rid, "coverage", result.verification, evidence, work, environment)
                self.store.checkpoint(rid, "clarify_context", {**context, "coverage_verification": [r.model_dump() for r in evidence]})
                raise Replan("clarify", "Resolve unknown coverage using the persisted verification evidence before planning changes")
            self._coverage_replan(rid, context, assessment, "unknown-coverage", digest(assessment),
                "Inspect the available project and historical specifications to resolve unknown coverage. "
                "Declare executable checks for existing behaviour. Ask the user only for genuinely missing "
                "product information, not for code locations or controller-owned evidence.")
        context["specification"] = assessment
        verification_only = False
        retained_verification = self.store.get(rid, "plan", {}).get("mode") == "verification_only"
        if all_satisfied and (retained_verification or not self.store.get(rid, "recovery/implementation_pending")):
            coverage_rereview.require_no_change_certification(self.store, rid)
            checks = result.verification or self.config.load().verification
            if not checks:
                self._coverage_replan(rid, context, assessment, "coverage-evidence", source_hash,
                    "Satisfied coverage lacks executable verification. Inspect existing source and test runners "
                    "and propose verification commands for the current project. Do not claim success or "
                    "reimplement satisfied behaviour; the controller must execute and validate the checks.")
            if getattr(result, "output_protocol", None) == "workspace-files-v1":
                evidence = self._intake_checks(rid, checks)
            else:
                environment = await self._environment(work, rid,
                    parse_plan(self.store.get(rid, "plan")) if retained_verification else None)
                evidence = await self._run_checks(rid, checks, work, environment)
            if getattr(result, "output_protocol", None) != "workspace-files-v1":
                self._replan_checks(rid, "coverage", checks, evidence, work, environment)
            self.store.checkpoint(rid, "coverage_checks", [r.model_dump() for r in evidence])
            if passed(evidence):
                previous_contract = next((r["id"] for r in self.store.successful()
                    if r["data"].get("verified_source_hash") == source_hash and self.store.get(r["id"], "prototype")
                    and self.store.get(r["id"], "plan", {}).get("preview")), None)
                from .clause_migration import schedule
                runtime_clauses = any(c["evidence"] in {"interaction", "execution", "external"}
                                      for c in schedule(self.store, rid, assessment) or [])
                if not (admission or rebuilding or retained_verification or runtime_clauses) and (not result.frontend or previous_contract):
                    if stop_after:
                        reason = "prototype_not_applicable" if stop_after == "prototype" else "requested_stage_boundary"
                        self.store.update(rid, status="PAUSED", pause_reason=reason)
                        return self.store.run(rid)
                    return await self._finish_no_changes(rid, work, previous_contract or "current-baseline")
                verification_only = True
                context["planning_mode"] = "verification_only"
                context["coverage_verification"] = [r.model_dump() for r in evidence]
            else:
                self.store.checkpoint(rid, "clarify_context", {**context, "regression_evidence": [r.model_dump() for r in evidence]})
                raise Replan("clarify", "Coverage verification failed. Distinguish actual regressions from missing test infrastructure; do not reimplement satisfied behaviour.")
        if getattr(result, "output_protocol", None) == "workspace-files-v1":
            self._handoff_intake(rid, work, result)
        else:
            spec_dir = work / "docs/requirements"
            acceptance = "\n\n".join(f"### {r.id}: {r.description}\n" + "\n".join(f"- {a}" for a in r.acceptance) for r in result.requirements)
            atomic_write(spec_dir / f"{rid}.md", result.document + "\n\n## 验收条目\n\n" + acceptance + f"\n\n原始输入指纹：`{raw['hash']}`\n", 0o644)
        context.update(admission_context(lambda key: self.store.get(rid, key),
                                         shared_browsers=self.config.load().shared_cache.enabled))
        for stage in ("provider_research", "prototype", "design", "plan"):
            from .clause_migration import ensure_at_boundary
            if not admission and (stage != "prototype" or result.frontend) and await ensure_at_boundary(self, rid, assessment, stage):
                context.update(admission_context(lambda key: self.store.get(rid, key),
                    shared_browsers=self.config.load().shared_cache.enabled))
            if not admission and stage in {"provider_research", "design", "plan"} and not self.store.get(rid, stage):
                from .clause_migration import slot
                from .document_reassessment import restore
                if self.store.get(rid, slot(assessment)):
                    restore(self, rid, stage, work, context)
            if stage in {"design", "plan"}:
                from . import research_gate
                notes = research_gate.notes(self, rid, context.get("provider_research"))
                if notes:
                    context[research_gate.NOTES] = notes
            if stage == "prototype" and admission:
                context[stage] = admission[2]
                context["prototype_approval"] = await self._ensure_prototype_approval(rid, work, admission[2])
                if stage == stop_after:
                    self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                    return self.store.run(rid)
                continue
            if stage == "prototype" and not result.frontend:
                if stage == stop_after:
                    self.store.update(rid, status="PAUSED", pause_reason="prototype_not_applicable")
                    return self.store.run(rid)
                continue
            cached = self.store.get(rid, stage)
            if stage == "provider_research":
                recovery = ResearchAcquisitionRecovery(self)
                if admission and cached and cached.get("output_protocol") == "workspace-files-v1" and (
                        not self.store.get(rid, "candidate/provider_research", {}).get("integrated")
                        or not self.authority.accepted(rid, stage, cached)):
                    raise prototype_admission.Blocked("Admitted prototype requires the existing accepted research handoff")
                if cached and self.authority.accepted(rid, stage, cached):
                    # Reuse is not acquisition, but an unresolved recording failure
                    # still prevents any advancement through this stage.
                    hard = recovery.hard_error(rid)
                    if hard is not None:
                        raise hard
                    if self.store.has_event(rid, "research.acquisition_recording_failed"):
                        raise StateConflict("Historical research recording audit remains unresolved",
                                            phase="provider_research")
                else:
                    recovery.prepare(rid)
            if cached:
                if stage == "provider_research" and cached.get("output_protocol") == "workspace-files-v1":
                    context[stage] = await self._candidate_research(rid, work, context)
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
                if cached.get("output_protocol") == "workspace-files-v1" and stage in {"design", "plan"}:
                    if stage == "design":
                        cached = await self._candidate_design(rid, work, context)
                        context["design_review"] = DesignDocuments(self).context(rid, work)
                    else:
                        cached = await self._candidate_plan(rid, work, context, result, verification_only, rebuilding)
                    context[stage] = cached
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
                if stage == "provider_research":
                    try:
                        validate_research_output(cached)
                    except InvalidStructuredResponse as exc:
                        raise Replan(stage, str(exc)) from exc
                if (stage == "provider_research"
                        and (self.authority.author_scope(rid, stage)["correction"]
                             or PlanReviewRecovery(self).requires_research_review(rid))):
                    # Old versions could cache research without closing its correction.
                    # Review that exact retained document, including controller metadata;
                    # an older acceptance cannot settle a newer active dispute.
                    review = await self._review_research(rid, work, cached, cached.get("verified_sources", []))
                    self.store.checkpoints(rid, {stage: cached,
                        **PlanReviewRecovery(self).accept_research(rid, cached, review)})
                if stage == "design":
                    if not self.authority.accepted(rid, stage, cached):
                        await DesignDocuments(self).reaudit(rid, work, cached, context)
                    pending = self.store.get(rid, "candidate/design", {})
                    if "prepared" in pending:
                        DesignDocuments(self).verify(work, pending)
                    elif cached.get("files"):
                        raise Replan("design", "Legacy design files have no application/review receipt. "
                                     "Reconcile the archived proposal with current documents in the design gate; "
                                     "retain all accepted obligations and do not delegate these files to implementation.")
                    if "prepared" in pending:
                        context["design_review"] = DesignDocuments(self).context(rid, work)
                        if context["design_review"]["status"] != "approved":
                            raise Replan("design", "Current architecture needs a document-bound independent review receipt; "
                                         "retain the documents and review them in the design gate.")
                if stage == "plan" and not self.authority.accepted(rid, stage, cached):
                    await self.authority.reaudit_plan(rid, work, cached, context)
                context[stage] = cached
                if stage == "prototype":
                    context["prototype_approval"] = await self._ensure_prototype_approval(rid, work, cached)
                if stage == stop_after:
                    self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                    return self.store.run(rid)
                continue
            context["project"] = self.contexts.build(work)
            if stage == "prototype":
                visual = UIDesign(self.store, self.artifacts)
                catalog = self.store.get(rid, "prototype-versions") or {}
                selecting_version = bool(catalog and not catalog.get("selected"))
                if not selecting_version and not visual.sources(rid):
                    for previous in self.store.successful():
                        prior = self.store.get(previous["id"], "prototype")
                        approval = self.store.get(previous["id"], "prototype_approval", {})
                        if prior and self.approvals.human(previous["id"], work, prior.get("browser_actions", []),
                                                         approval, search_history=False):
                            visual.inherit(rid, previous["id"], assessment,
                                prototype_context(self, rid)["prototype_requirement_source"])
                            break
                reused = None
                if not result.ui_changes and not selecting_version:
                    for previous in self.store.successful():
                        approval = self.store.get(previous["id"], "prototype_approval", {})
                        prior = self.store.get(previous["id"], "prototype")
                        if prior and self.approvals.human(previous["id"], work, prior.get("browser_actions", []),
                                                         approval, search_history=False):
                            reused = prior
                            self.store.checkpoint(rid, "prototype_approval", approval)
                            break
                if reused:
                    context["prototype_approval"] = await self._ensure_prototype_approval(rid, work, reused)
                    self.store.checkpoint(rid, stage, reused)
                    context[stage] = reused
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
            if stage == "provider_research":
                pending_research = self.store.get(rid, "candidate/provider_research", {})
                if pending_research.get("output_protocol") == "workspace-files-v1" or not pending_research.get("document"):
                    context[stage] = await self._candidate_research(rid, work, context)
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
            if stage == "design" and not self.store.get(rid, "candidate/design", {}).get("document"):
                stage_data = await self._candidate_design(rid, work, context)
                context[stage] = stage_data
                context["design_review"] = DesignDocuments(self).context(rid, work)
                if stage == stop_after:
                    self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                    return self.store.run(rid)
                continue
            schema = (PlanResult if stage == "plan" else ResearchRecoveryDocument
                      if stage == "provider_research" and ResearchAcquisitionRecovery(self).active(rid)
                      else DocumentResult)
            if stage == "plan":
                PlanReviewRecovery(self).recover(rid, work)
                origin_state = self.store.task_origin_state(rid)
                if set(origin_state["budgets"]) - set(origin_state["origins"].values()):
                    raise Replan("plan", "Task origin history is missing for consumed task budgets; restore the registry before planning")
                context["task_origins"] = origin_state["origins"]
                context["task_budgets"] = origin_state["budgets"]
                context["unresolved_issues"] = [issue for issue in IssueLedger(self.store, self.artifacts).unresolved(rid)
                                                if issue["scope"] == "plan-review"]
                if not self.store.get(rid, "candidate/plan", {}).get("document"):
                    stage_data = await self._candidate_plan(rid, work, context, result, verification_only, rebuilding)
                    context[stage] = stage_data
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
            if stage == "prototype":
                document, retrieved = await self._prepare_prototype(rid, work, result, assessment, context, original)
                if getattr(document, "output_protocol", None) == "workspace-files-v1":
                    context[stage] = self.store.get(rid, stage)
                    if stage == stop_after:
                        self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                        return self.store.run(rid)
                    continue
            else:
                pending_key = "candidate/" + stage
                pending = self.store.get(rid, pending_key, {})
                if stage == "design" and "prepared" not in pending:
                    if pending.get("document") and "proposal_source_hash" not in pending:
                        raise Replan("design", "Legacy design candidate has no source binding; preserve it and "
                                     "regenerate against the current architecture before applying its files.")
                    if not pending.get("document"):
                        pending["proposal_source_hash"] = tree_hash(work)
                document = (schema.model_validate(pending["document"]) if pending.get("document") else
                            await self._invoke(stage, context, schema, work, rid, stage))
                if stage == "provider_research":
                    try:
                        validate_research_output(document.model_dump())
                    except InvalidStructuredResponse as exc:
                        raise Replan(stage, str(exc)) from exc
                self.store.checkpoint(rid, pending_key, {**pending, "document": document.model_dump()})
                if stage == "design" and document.questions:
                    document = await DesignDocuments(self).refresh_questions(rid, work, document, context)
                    pending = self.store.get(rid, pending_key, {})
                if isinstance(document, DocumentResult) and document.questions:
                    answer = await self._questions(rid, stage, document.questions, digest(document.model_dump()))
                    context[stage + "_answer"] = answer
                    if stage == "design":
                        context["project"] = self.contexts.build(work)
                        pending["proposal_source_hash"] = tree_hash(work)
                    document = await self._invoke(stage, context, schema, work, rid, stage)
                    self.store.checkpoint(rid, pending_key, {**pending, "document": document.model_dump()})
                    if document.questions:
                        raise AA2Error(f"{stage} still has unresolved questions")
                retrieved = []
            if stage == "design":
                try:
                    document, review = await DesignDocuments(self).prepare(rid, work, document, context)
                except (PolicyViolation, PatchRepairExhausted) as exc:
                    raise Replan("design", str(exc)) from exc
                if not review.approved:
                    details = "".join(f"\n[{f.severity}] {f.location}: {f.description}\n{f.resolution}"
                                      for f in review.findings)
                    raise Replan("design", review.summary + details)
                context["design_review"] = DesignDocuments(self).context(rid, work)
            if stage == "provider_research":
                review = None
                acquisition = ResearchAcquisitionRecovery(self)
                # Questions or author revision may have changed the candidate since
                # stage entry. Recheck local cache coverage before any verification.
                acquisition.prepare_wait(rid)
                acquisition.validate(rid, document)
                if getattr(document, "acquisition_resolution", None) and document.acquisition_resolution.status == "blocked":
                    acquisition.block(rid, "Research could not find a useful permitted continuation.", document.model_dump())
                if (document.sources or self.authority.author_scope(rid, stage)["correction"]
                        or PlanReviewRecovery(self).requires_research_review(rid) or acquisition.active(rid)):
                    replan_invalid_source_urls(document.model_dump())
                    service = self._research_service(rid)
                    service.document_authorizations = tuple(self.config.load().research_document_authorizations)
                    dispatch = acquisition.dispatch_binding(rid, document)
                    service.ledger = acquisition.begin(rid, document, dispatch)
                    try:
                        retrieved = await service.verify(document.sources)
                    except BaseException as exc:
                        exc.acquisition_dispatch = dispatch
                        recording_error = getattr(exc, "acquisition_document_recording_error", None)
                        if recording_error is not None:
                            acquisition.recording_failed(rid, document, exc, recording_error)
                        try:
                            acquisition.observe(rid, document, exc, control=not isinstance(exc, Exception))
                        except (Replan, HumanIntervention) as observation_error:
                            if isinstance(exc, Exception):
                                raise  # Preserve the existing intentional recovery boundary.
                            acquisition.recording_failed(rid, document, exc, observation_error)
                        except Exception as observation_error:
                            acquisition.recording_failed(rid, document, exc, observation_error)
                        raise
                    review = await self._review_research(rid, work, document.model_dump(), retrieved)
            if stage == "plan":
                self._replan_contract(rid, "plan", False)
                unmet = {c.requirement_id for c in result.coverage if c.status != "satisfied"}
                if not verification_only and not unmet:
                    unmet = {r.id for r in result.requirements}
                try:
                    if verification_only and document.mode != "verification_only":
                        raise AA2Error("Satisfied coverage requires a verification-only contract without implementation tasks")
                    validate_plan(document, unmet, coverage_verified=verification_only)
                    unsupported = validate_obligations(document, context)
                    context["unsupported_evidence_obligations"] = unsupported
                    for task in document.tasks:
                        verification_commands(task.checks, work, document.runtime_prepare)
                    context["verification_contract"] = self._verification_contract(verification_commands(
                        [*document.final_checks, *document.runtime_probes], work, document.runtime_prepare, prepare_all=True))
                except AA2Error as exc:
                    raise Replan("plan", str(exc)) from exc
                if not document.runtime_probes:
                    raise Replan("plan", "Declare lightweight runtime_probes that exercise the implemented application without user/production data writes")
                prior = self.store.get(rid, "task_origins", {})
                # Validate against history, not tasks newly registered in this plan.
                origins = dict(prior)
                for task in document.tasks:
                    if task.id in prior:
                        task.origin_id = prior[task.id]
                    elif prior and task.origin_id not in set(prior.values()):
                        raise Replan("plan", f"Replacement task {task.id} must retain an existing origin_id so budgets cannot reset")
                    else:
                        task.origin_id = task.origin_id or task.id
                    origins[task.id] = task.origin_id
                self.store.checkpoint(rid, "task_origins", origins)
                # Registration changes the controller state after the planner's
                # input was built. Review the validated state, not that stale input.
                context["task_origins"] = origins
                context["task_origin_validation"] = {
                    "status": "passed", "registration": "existing" if prior else "initial",
                    "prior_origins": prior, "budget_counters_unchanged": True,
                    "scope": "task origin registration and budget inheritance only; independent plan review still required",
                }
                if result.frontend and document.preview is None:
                    raise Replan("plan", "Frontend plan requires a runnable preview and route mapping")
                self._replan_contract(rid, "plan", True)
                review_context = {**context, "plan": document.model_dump(), "review_kind": "plan",
                                  "evidence_candidate_hash": digest(document.model_dump())}
                review = await self._invoke("review", review_context, EvidencePlanReview,
                                            work, rid, "plan-review", fresh=True)
                review_context = self.authority.context(rid, review, review_context)
                details = "".join(f"\n\n[{f.severity}] {f.location}\n{f.description}\n证据：{f.evidence}\n修复要求：{f.resolution}"
                                  for f in review.findings)
                try:
                    current_admission = admission_context(lambda key: self.store.get(rid, key),
                        shared_browsers=self.config.load().shared_cache.enabled)
                    if any(review_context.get(key) != value for key, value in current_admission.items()):
                        raise AA2Error("Plan admission source/capability changed during review; retain the stale candidate")
                    validate_admission_review(document, review, review_context)
                except HumanIntervention:
                    self.store.checkpoint(rid, "evidence_admission/blocked", {
                        "plan": document.model_dump(), "review": review.model_dump(), "context": review_context})
                    raise
                except AA2Error as exc:
                    PlanReviewRecovery(self).route(rid, work, document.model_dump(), review,
                                                   upstream_context=review_context)
                    raise Replan("plan", str(exc) + "\n" + review.summary + details) from exc
                self.store.checkpoint(rid, "evidence_admission/initial",
                                      admission_record(document, review, review_context))
            if stage != "design" and not (stage == "plan" and rebuilding):
                atomic_write(work / "docs/aa2" / f"{stage}.md", document.document, 0o644)
            stage_data = document.model_dump()
            if retrieved:
                stage_data["verified_sources"] = [{k: v for k, v in source.items() if k != "excerpt"} for source in retrieved]
                context.pop("selected_design_sources", None)
            updates = {stage: stage_data}
            if stage == "plan":
                from .check_production import activation_updates
                updates.update(activation_updates(self.store.get(rid, "evidence_admission/initial")))
            if stage in {"design", "plan"}:
                updates.update(self.authority.acceptance(rid, stage, stage_data, review))
            elif stage == "provider_research" and review is not None:
                updates.update(PlanReviewRecovery(self).accept_research(rid, stage_data, review))
                # Receipt binds the author's proposal; verified_sources is only
                # controller metadata appended after independent review.
                updates.update(ResearchAcquisitionRecovery(self).acceptance(rid, document.model_dump(), review, retrieved))
            if stage == "plan" and rebuilding:
                self.authority.commit(rid, stage, stage_data, review, updates, work)
                atomic_write(work / "docs/aa2" / f"{stage}.md", document.document, 0o644)
            else:
                self.store.checkpoints(rid, updates)
            context[stage] = stage_data
            if stage == stop_after:
                self.store.update(rid, status="PAUSED", stage=stage, pause_reason="requested_stage_boundary")
                return self.store.run(rid)
        if self.store.get(rid, CONTRACT_REENTRY):
            raise StateConflict("Contract rebuild must finish independent preservation review before execution")
        plan = parse_plan(self.store.get(rid, "plan"))
        if not self.store.get(rid, "plan_revision/current"):
            self.store.checkpoint(rid, "plan_revision/current", {"version": 1, "revision": 1})
        materialize_plan(self.store, rid, work, plan)
        self.workspaces.checkpoint(work, f"refs/aa2/{rid}/design", "aa2: requirements and design baseline")
        if plan.mode == "verification_only":
            if not verification_only:
                raise AA2Error("Verification-only plan no longer has verified satisfied coverage")
            self.store.checkpoint(rid, "develop/done", [])
            safe_event(self.store, rid, "tasks.planned", {"total": 0, "done": 0})
        else:
            await self._develop(rid, work, plan, context)
        pending_readme = self.store.get(rid, "candidate/readme") or {}
        if not isinstance(pending_readme, dict):
            raise StateConflict("Final documentation journal is not a recognized operation")
        persisted_readme = (self.store.get(rid, "readme") or pending_readme.get("document")
                            or self.store.get(rid, "invocation/readme", {}).get("result"))
        legacy_readme = (isinstance(persisted_readme, dict) and "output_protocol" not in persisted_readme
                        and isinstance(persisted_readme.get("document"), str)
                        and isinstance(persisted_readme.get("files"), list))
        if ("output_protocol" in pending_readme and pending_readme["output_protocol"] != "workspace-files-v1"
                or pending_readme.get("output_protocol") != "workspace-files-v1"
                and any(name in pending_readme for name in ("candidate", "spec", "metadata"))
                or persisted_readme and not legacy_readme and (not isinstance(persisted_readme, dict)
                    or persisted_readme.get("output_protocol") != "workspace-files-v1")):
            raise StateConflict("Final documentation lost its explicit protocol; preserve its original source and operation")
        if pending_readme.get("output_protocol") == "workspace-files-v1" or not legacy_readme:
            from .candidate_final import CandidateFinal
            return await CandidateFinal(self).execute(rid, work, plan, context, result, assessment, verification_only)
        if not self.store.get(rid, "readme"):
            pending = self.store.get(rid, "candidate/readme", {})
            docs = (DocumentResult.model_validate(pending["document"]) if pending.get("document") else
                    await self._invoke("readme", {**context, "project": self.contexts.build(work)}, DocumentResult,
                                       work, rid, "readme", _persisted_only=True))
            self.store.checkpoint(rid, "candidate/readme", {**pending, "document": docs.model_dump()})
            patch = pending.get("patch")
            if patch is None:
                try:
                    files, patch = await self.patch_repair.prepare(rid, work, docs.files,
                        ["README.md", "docs", ".env.example"], stage="readme", context=context, operation="readme")
                except (PolicyViolation, PatchRepairExhausted) as exc:
                    raise Replan("readme", str(exc)) from exc
                docs = docs.model_copy(update={"files": files})
            self.store.checkpoint(rid, "candidate/readme", {"document": docs.model_dump(), "patch": patch})
            validate_stage_writes("readme", patch, ["README.md", "docs", ".env.example"])
            apply_prepared(work, patch)
            self.store.checkpoint(rid, "readme", docs.model_dump())
        self._agent_instructions(work, plan)
        self._runtime_instructions(work)
        if ProjectProfile.detect(work, self.config.load().project_profile).has_frontend and not plan.runtime_prepare:
            raise Replan("plan", "Frontend delivery requires runtime_prepare commands to rebuild primary-workdir outputs after frozen dependency installation")
        environment = await self._environment(work, rid, plan)
        self._export_environment(work, environment)
        candidate = self.workspaces.checkpoint(work, f"refs/aa2/{rid}/candidate", "aa2: delivery candidate")
        checkout_policy = self.workspaces.normalize_checkout(work, candidate)
        self.store.checkpoint(rid, "verify/checkout_policy", checkout_policy)
        candidate_hash = tree_hash(work)
        if result.frontend:
            context["prototype_approval"] = await self._ensure_prototype_approval(rid, work)
        return await self._verify_final(rid, work, plan, context, result, assessment, verification_only,
                                        candidate, candidate_hash, environment)

    async def _verify_final(self, rid, work, plan, context, result, assessment, verification_only,
                            candidate, candidate_hash, environment, *, candidate_ref=None, review_operation="final-review",
                            defer_task_states=False, inspection_episode=None):
        evidence_phase = "final"
        if candidate_ref is not None and review_operation.startswith("reintegration-review/"):
            purpose = self.authoring.candidates.record(candidate_ref)["spec"]["purpose"]
            if purpose in {"delivery_recheck", "delivery_repair"}:
                evidence_phase = "reintegration"
        verify_key = digest([candidate_hash, environment.fingerprint, plan.model_dump(), assessment,
                             self.store.get(rid, "prototype_approval", {}), context.get("provider_research", {}),
                             *([candidate_ref.model_dump()] if candidate_ref is not None else []),
                             *([inspection_episode] if inspection_episode is not None else [])])
        previous_checks = self.store.get(rid, "verify/checks", []) if self.store.get(rid, "verify/identity") == verify_key else []
        evidence = [CheckResult.model_validate(c) for c in previous_checks]
        commands = self._candidate_checks(plan, work)
        context["verification_contract"] = self._verification_contract(commands)
        if (not reusable(commands, evidence, work, environment, self.artifacts).allowed
                or not ReviewEvidence(self.store).retain(rid, consumer_key(), [c.model_dump() for c in evidence])):
            observation_round = self.store.get(rid, "automation/final-round", 0) + 1
            self.store.checkpoint(rid, "automation/final-round", observation_round)
            evidence = await self._checks(rid, commands, work, environment,
                **({"operation": ["same_source_inspection", inspection_episode]} if inspection_episode is not None else {}))
        observation_round = self.store.get(rid, "automation/final-round", 0)
        self.store.checkpoint(rid, "verify/identity", verify_key)
        self.store.checkpoint(rid, "verify/checks", [r.model_dump() for r in evidence])
        self._replan_checks(rid, "final-checks", commands, evidence, work, environment,
                            **({"defer_task_states": True} if defer_task_states else {}))
        if not passed(evidence):
            self._final_progress(rid, plan, observation_round, frontend=result.frontend, complete_action=candidate_ref is None)
            raise RecoveryNeeded(check_failure(commands, evidence, step="final_checks", evidence_ref="verify/checks"))
        self._require_candidate_evidence(rid, commands, evidence, work, environment,
                                         phase=evidence_phase, expected_source=candidate_hash)
        visuals = []
        if ProjectProfile.detect(work, self.config.load().project_profile).has_frontend and not result.frontend:
            raise Replan("clarify", "Implementation introduced a frontend without a prototype and browser verification contract")
        if result.frontend:
            self._task_approval_context(rid, work, context)
            await self._ensure_browser(rid, work)
            try:
                with observe_activity(self.store, rid, "实现界面浏览器验收"):
                    if candidate_ref is not None:
                        from .candidate_final import CandidateFinal
                        visuals = await CandidateFinal(self).browser(rid, candidate_ref, plan.preview, environment)
                    else:
                        visuals = await inspect_application(plan.preview, work, self.store.root / "visuals" / rid / "implemented",
                                                            environment, self.sandbox, self.store.root)
            except PrototypeBrowserError as exc:
                visuals = self._archive_visuals(exc.results)
                self.store.checkpoint(rid, "verify/visuals", visuals)
                self._final_progress(rid, plan, observation_round, frontend=True, visuals=visuals, complete_action=candidate_ref is None)
                raise RecoveryNeeded(FailureRecord.create(kind="checks", component="browser", origin_id="final",
                    step="application_browser", obligations=[r.id for r in result.requirements], evidence_refs=["verify/visuals"],
                    evidence={"results": visuals, "error": str(exc)})) from exc
            visuals = self._archive_visuals(visuals)
            self.store.checkpoint(rid, "verify/visuals", visuals)
            self._replan_evidence(rid, "application-browser", browser_criteria(plan.preview.actions, visuals),
                                  source_hash=tree_hash(work))
        context["verification_observation"] = self._require_candidate_evidence(
            rid, commands, evidence, work, environment, phase=evidence_phase, expected_source=candidate_hash)
        context.update(self._task_design_context(rid, work))
        context["source_history"] = SourceHistory(self).collect_plan(rid, work, plan)
        context["preview_contracts"] = PreviewEvidence(self).contracts(rid, plan)
        comparison = UIComparison(self).final(rid, plan, visuals)
        context.update(comparison)
        review_key = digest([verify_key, [r.model_dump() for r in evidence], visuals,
                             context["design_review"], context["source_history"], context["preview_contracts"],
                             context["verification_observation"], *([comparison] if comparison else [])])
        cached_review = self.store.get(rid, "verify/review") if self.store.get(rid, "verify/review_identity") == review_key else None
        if cached_review and not self.authority.reusable(rid, cached_review):
            cached_review = None
        if cached_review:
            review = ReviewResult.model_validate(cached_review)
        else:
            from .ordinary_provider_ticket import final_review_source
            request = {**context, "project": self.contexts.build(work),
                       "evidence": [r.model_dump() for r in evidence], "implemented_visuals": visuals,
                       "approved_prototype_visuals": self.store.get(rid, "prototype_approval", {}).get("visuals", []),
                       "prototype_approval": context.get("prototype_approval", {})}
            with final_review_source(self.store, candidate_ref, review_operation, request):
                review = await self._invoke("verify", request, ReviewResult, work, rid, review_operation, fresh=True,
                    **({"interactive_retry": False, "workspace_access": self._final_review_access(candidate_ref)}
                       if candidate_ref is not None else {}))
        if not review.approved:
            ReviewEvidence(self.store).complete(rid, consumer_key(), [r.model_dump() for r in evidence],
                updates={"verify/review": review.model_dump()})
            self._final_progress(rid, plan, observation_round, frontend=result.frontend, visuals=visuals, complete_action=candidate_ref is None)
            raise RecoveryNeeded(FailureRecord.create(kind="review", component="final_review", origin_id="final",
                step="final_review", obligations=[r.id for r in result.requirements], evidence_refs=["verify/review", "verify/checks"],
                evidence={"review": review.model_dump(), "checks": [r.model_dump() for r in evidence]}))
        self._task_design_context(rid, work)
        if candidate_ref is not None:
            self.authoring.candidates.verify_seal(candidate_ref, candidate_ref.seal)
            if tree_hash(work) != candidate_hash:
                raise StateConflict("Final candidate changed during verification")
        elif (git(work, "rev-parse", "HEAD") != candidate or tree_hash(work) != candidate_hash
                or git(work, "diff", "--name-only", "HEAD")):
            raise StateConflict("Candidate changed during verification")
        self._require_candidate_evidence(rid, commands, evidence, work, environment,
                                         phase=evidence_phase, expected_source=candidate_hash)
        if candidate_ref is not None:
            return {"review": review.model_dump(), "checks": [r.model_dump() for r in evidence],
                    "review_identity": review_key, "verification_identity": verify_key,
                    "observation_round": observation_round, "visuals": visuals,
                    "visual_checkpoint": self.store.get(rid, "verify/visuals")}
        ReviewEvidence(self.store).complete(rid, consumer_key(), [r.model_dump() for r in evidence],
            updates={"verify/review": review.model_dump(), "verify/review_identity": review_key})
        self._final_progress(rid, plan, observation_round, frontend=result.frontend, visuals=visuals, approved=True)
        self._task_approval_context(rid, work, context)
        self.store.update(rid, external_dependencies=bool(context.get("provider_research", {}).get("sources")))
        return await self.delivery.finish(rid, candidate=candidate, work=work, environment=environment, plan=plan,
                                          outcome="NO_CHANGES" if verification_only else "DELIVERED")

    @staticmethod
    def _final_review_access(ref):
        from .candidate_workspace import WorkspaceAccess
        return WorkspaceAccess(mode="read_only", purpose="final_review", candidate=ref, input_seal=ref.seal)

    async def _environment(self, work, rid, plan=None):
        key = "infrastructure/environment/" + digest([str(work), tree_hash(work)])
        while True:
            failures = self.store.get(rid, key, 0)
            permit = None
            if failures > self.config.load().execution.infra_retries:
                from .recovery import RecoveryDecision
                record = FailureRecord.create(kind="environment", component="infrastructure",
                    origin_id="environment/" + digest(str(work)), step="environment_retry", obligations=[key],
                    evidence_refs=[key], evidence={"attempts": failures,
                        "last_failure": self.store.get(rid, f"recovery/infrastructure/{digest(key)}/{failures}", {})})
                active = {"attempt": failures + 1, "failure": record.model_dump()}
                suggested = RecoveryDecision(failure_id=record.id, action="recheck", budget_owner=record.origin_id,
                    reason="环境准备的单次重试已结束，评估是否再次准备同一环境", evidence_refs=[key])
                _, permit = await self.recovery_policy.authorize(rid, record, active, work, None, suggested,
                    operation=f"environment/{failures}", force_decision=True, candidates={"recheck": suggested})
                self.recovery_policy.start(rid, permit)
            try:
                environment = await self._environment_once(work, rid, plan)
                self.recovery_policy.complete(rid, permit, {"status": "verified", "environment_hash": environment.fingerprint})
                if permit:
                    self.recovery_policy.finish_cycle(rid, active, {"status": "verified"})
                return environment
            except RetryableInfrastructureError as exc:
                from .installation_failure import failure_evidence
                self.store.checkpoints(rid, {key: failures + 1,
                    f"recovery/infrastructure/{digest(key)}/{failures + 1}": {
                        "component": "environment", "workspace": str(work), "error": str(exc),
                        **failure_evidence(exc)}})
                self.store.event(rid, "environment.retrying", {"failure": failures + 1, "error": str(exc)})
                self.recovery_policy.complete(rid, permit, {"status": "failed", "attempt": failures + 1})
                if permit:
                    self.recovery_policy.finish_cycle(rid, active, {"status": "failed"})
                await asyncio.sleep(min(2 ** failures, 8))

    async def _environment_once(self, work, rid, plan=None):
        await self._storage_boundary(rid, "environment")
        profile = ProjectProfile.detect(work, self.config.load().project_profile)
        with observe_activity(self.store, rid, f"准备项目环境（{work.name}）｜{profile.name}"):
            self.store.event(rid, "environment.preparing", {"profile": profile.name})
            for name in ("conda", "npm", "design"):
                cache = self.store.root / "cache" / name
                cache.mkdir(parents=True, exist_ok=True)
                self.resources.register(cache, "cache", rid)
            environment = await self.environments.ensure(work, profile.name, plan.environment_file if plan else "",
                                                          plan.requirements_file if plan else "")
            self.resources.register(environment.prefix, "environment", rid)
            for directory in profile.node_roots:
                await self.environments.install_node(directory, environment)
            environment = await self.environments.with_resolution(work, environment)
            self.store.event(rid, "environment.ready", {"fingerprint": environment.fingerprint})
            return environment

    async def _develop(self, rid, integration, plan, context):
        try:
            UIComparison(self).current(rid, plan)
        except StateConflict:
            raise
        except AA2Error as error:
            raise Replan("plan", str(error)) from error
        cfg = self.config.load()
        from .codex_ordinary_scope import active as ordinary_codex
        from .codex_project_scope import active as first_codex_project
        scoped = ordinary_codex(self.store.root)
        first_project = first_codex_project(self.store,rid)
        if first_project and len(plan.tasks)!=1:
            raise PolicyViolation("The first isolated Codex project must retain its single task")
        from .delivery_design_reentry import (
            DeliveryDesignReentry,
            authority_read_snapshot,
            current_published_plan_consumer,
        )
        published = current_published_plan_consumer(self, rid)
        if (scoped is not None or first_project) and published is not None:
            raise PolicyViolation("Isolated Codex review cannot resume a design-plan task handoff")
        design_owner = DeliveryDesignReentry(self) if published is not None else None
        design_key = published["delivery_design_reentry"] if published is not None else None
        affected = set()
        if design_owner is not None:
            activation = self.store.get(rid, design_key + "/plan-activation")
            if (integration != Path(activation["journal"]["integration"])
                    or plan != parse_plan(self.store.get(rid, "plan"))):
                raise StateConflict('Design-plan development lost its exact plan/integration source')
            with authority_read_snapshot(self.store) as db:
                _, mapping = design_owner.require_task_transition_db(db, rid, design_key)
            affected = set(mapping["controller_impact"]["affected"])
            # Git may have completed while develop/done was still unpublished.
            # Reconcile that exact intent before selecting the current base.
            reconciled = False
            for task in plan.tasks:
                if self.store.get(rid, design_key + "/task-handoff/" + task.id) is not None:
                    design_owner.integrate_task(rid, design_key, task)
                    reconciled = True
            if reconciled:
                design_owner.finish_task_batch(rid, design_key)
        from .candidate_preparation_success import entry as preparation_entry
        from .task_plan_continuity import retained_record
        if scoped is not None or first_project:
            # This limited isolated route cannot take another task's handoff.
            # Resume of a single pending reviewer is not permission to complete
            # a sibling's prepared merge, done update or Git anchor.
            done = set(self.store.get(rid, "develop/done", []))
            for task in plan.tasks:
                saved = self.store.get(rid, "develop/task/" + task.id, {})
                if not saved.get("candidate"):
                    continue
                prefix = "candidate-environment-prerequisite/" + saved["candidate"]["id"]
                journal = self.store.get(rid, prefix + "/task-integration")
                if journal is not None and (not isinstance(journal, dict) or journal.get("phase") != "completed"
                        or task.id not in done or not self.store.get(rid, prefix + "/task-integration-done")
                        or not self.store.get(rid, prefix + "/task-integration-anchor")):
                    raise PolicyViolation("Isolated Codex review cannot complete a pending task integration")
        elif design_owner is None:
            from .candidate_preparation_handoff import finish_anchor as preparation_anchor
            from .candidate_preparation_handoff import integrate as preparation_integrate
            for task in plan.tasks:
                retained = self.store.get(rid, 'develop/task/' + task.id, {})
                if not retained.get('candidate'):
                    continue
                preparation_key = 'candidate-environment-prerequisite/' + retained['candidate']['id']
                if self.store.get(rid, preparation_key + '/task-integration') is not None:
                    original_context = self.store.get(rid, preparation_key + '/task-review-input')['context']
                    preparation_integrate(self, rid, task, plan, retained, original_context, integration)
                    preparation_anchor(self, rid, task, plan, retained, original_context, integration)
        for task in plan.tasks:
            saved = self.store.get(rid, "develop/task/" + task.id, {})
            if design_owner is None and saved.get('candidate'):
                preparation_key = 'candidate-environment-prerequisite/' + saved['candidate']['id']
                original = self.store.get(rid, preparation_key + '/task-review-input')
                if preparation_entry(self, rid, task, plan, saved, original['context'] if original else context) is not None:
                    continue  # Exact same-authority completed proof; no new review/contract.
            if task.id in self.store.get(rid, "develop/done", []) or retained_record(saved):
                if scoped is not None or first_project:
                    retained_review = saved.get("review", {})
                    if not retained_review.get("approved") or not self.authority.reusable(rid, retained_review):
                        raise PolicyViolation("Isolated Codex review cannot re-audit another task")
                else:
                    self.authority.retain_task(rid, task, saved, work=integration)
        done = set(self.store.get(rid, "develop/done", []))
        positions = {task.id: index for index, task in enumerate(plan.tasks, 1)}
        safe_event(self.store, rid, "tasks.planned", {"total": len(plan.tasks), "done": len(done)})
        while len(done) < len(plan.tasks):
            if context.get("specification", {}).get("frontend"):
                context["prototype_approval"] = await self._ensure_prototype_approval(rid, integration)
            await self._storage_boundary(rid, "generation")
            base = git(integration, "rev-parse", "HEAD")
            from .output_limit_recovery import Incident
            from .task_repair_order import dispatched_repair
            incident = Incident(self.store, rid)
            priority = incident.priority(plan.tasks, done)
            repair = None if priority else dispatched_repair(self, rid, plan, done, base)
            if priority:
                batch = priority
            elif repair:
                batch = [repair[0]]
                self.store.event(rid, "task.repair_prioritized", repair[1])
            else:
                batch = ready_batch(plan.tasks, done, cfg.execution.max_parallel_tasks)
            if scoped is not None:
                batch = [task for task in batch if task.id == scoped.task]
                if len(batch) != 1:
                    raise PolicyViolation("The original pending Codex review is not the next ordinary task")
            if not batch:
                raise Replan("plan", "Task graph cannot make progress; reconcile accepted task dependencies")
            from .task_batch import collect_batch
            for task in batch:
                safe_event(self.store, rid, "task.started", {
                    "task": task.id, "title": task.title,
                    "index": positions[task.id], "total": len(plan.tasks),
                })
            inspected = {}
            preparations = {}
            for task in batch:
                retained = self.store.get(rid, 'develop/task/' + task.id, {})
                if design_owner is None and retained.get('candidate'):
                    preparation_key = 'candidate-environment-prerequisite/' + retained['candidate']['id']
                    if self.store.get(rid, preparation_key + '/input') is not None:
                        preparations[task.id] = retained['candidate']['id']
                permit = self.store.get(rid, retained.get('recovery_permit', ''), {})
                if (retained.get('generator_inspection_success') or retained.get('candidate_environment_failure')
                        and retained.get('phase') == 'reverify' and permit.get('action', {}).get('action') == 'recheck'):
                    inspected[task.id] = retained.get('candidate', {}).get('id')
            integration_image = None
            if inspected or preparations:
                from .candidate_task_handoff import snapshot as integration_snapshot
                integration_image = integration_snapshot(self, integration, base)
            outcomes = await collect_batch([self._observed_task(rid, task, base, plan, context) for task in batch])
            if scoped is not None or first_project:
                if len(outcomes)==1 and isinstance(outcomes[0],BaseException):
                    raise outcomes[0]
                raise PolicyViolation("Isolated Codex resume cannot proceed to task integration")
            failures = []
            integrated_preparations = {}
            for task, outcome in zip(batch, outcomes):
                if isinstance(outcome, BaseException):
                    failures.append(outcome)
                    continue
                if task.id in inspected:
                    from .candidate_generator_success import require_completed
                    current = self.store.get(rid, 'develop/task/' + task.id, {})
                    if (not current.get('generator_inspection_success')
                            or current.get('candidate', {}).get('id') != inspected[task.id]
                            or require_completed(self, rid, task, current) != outcome):
                        raise StateConflict('Inspected task changed while awaiting its batch; do not integrate')
                try:
                    if design_owner is not None and task.id in affected:
                        current = self.store.get(rid, 'develop/task/' + task.id, {})
                        if not current.get('plan_recheck') or current.get('commit') != outcome:
                            raise StateConflict('Design-plan task handoff lacks its exact completed inspection')
                        design_owner.integrate_task(rid, design_key, task)
                    elif task.id in inspected:
                        from .candidate_task_handoff import integrate as integrate_inspected
                        integration_image = integrate_inspected(self, rid, task, current, integration, integration_image)
                    elif task.id in preparations:
                        current = self.store.get(rid, 'develop/task/' + task.id, {})
                        if current.get('candidate', {}).get('id') != preparations[task.id] or current.get('commit') != outcome:
                            raise StateConflict('Preparation task changed while awaiting its batch')
                        preparation_key = 'candidate-environment-prerequisite/' + preparations[task.id]
                        original_context = self.store.get(rid, preparation_key + '/task-review-input')['context']
                        integration_image = preparation_integrate(self, rid, task, plan, current, original_context,
                            integration, before=integration_image)
                        from .candidate_preparation_success import (
                            require_completed as require_preparation_completed,
                        )
                        if require_preparation_completed(self, rid, task, plan, current, original_context) != outcome:
                            raise StateConflict('Preparation handoff evidence changed after integration returned')
                        integrated_preparations[task.id] = preparations[task.id]
                    else:
                        if integration_image is not None and integration_snapshot(self, integration, integration_image['head']) != integration_image:
                            raise StateConflict('Integration source changed during its controlled batch')
                        self.workspaces.integrate(integration, outcome)
                        if integration_image is not None:
                            integration_image = integration_snapshot(self, integration, git(integration, 'rev-parse', 'HEAD'))
                except AA2Error as exc:
                    if (task.id in inspected or task.id in preparations or design_owner is not None) and isinstance(exc, StateConflict):
                        raise
                    if incident.active():
                        raise incident.stop("integration_failure_" + type(exc).__name__) from exc
                    raise RecoveryNeeded(FailureRecord.create(kind="integration", component="workspace", origin_id=task.origin_id or task.id,
                        task_id=task.id, step="integration", obligations=task.requirement_ids,
                        evidence_refs=["develop/task/" + task.id], evidence={"error": str(exc), "commit": outcome})) from exc
                if design_owner is not None or task.id in preparations:
                    if design_owner is not None:
                        design_owner.require_current(rid, design_key)
                    done = set(self.store.get(rid, "develop/done", []))
                    if task.id not in done:
                        raise StateConflict('Task handoff did not publish its verified done consumer')
                else:
                    done.add(task.id)
                    self.store.checkpoint(rid, "develop/done", sorted(done))
                incident.integrated(task.id)
                self.store.event(rid, "task.integrated", {"task": task.id, "done": len(done), "total": len(plan.tasks)})
                saved_task = self.store.get(rid, f"develop/task/{task.id}", {})
                if saved_task.get("workspace") and saved_task.get("recovery_ref"):
                    self.resources.retire_worktree(Path(saved_task["workspace"]), saved_task["recovery_ref"])
            if design_owner is not None:
                design_owner.finish_task_batch(rid, design_key)
            elif preparations:
                self._finish_preparation_batch(rid, integration, plan, integrated_preparations, integration_image)
            else:
                self.workspaces.checkpoint(integration, f"refs/aa2/{rid}/integration", "aa2: integrated tasks")
            if failures:
                raise failures[0]

    def _finish_preparation_batch(self, rid, integration, plan, preparations, scene):
        """Validate published done and anchor only accepted bytes; never stage files."""
        from .candidate_preparation_handoff import finish_anchor
        from .candidate_task_handoff import snapshot
        if snapshot(self, integration, scene['head']) != scene:
            raise StateConflict('Preparation integration changed after its merge returned')
        for task in plan.tasks:
            if task.id not in preparations:
                continue
            saved = self.store.get(rid, 'develop/task/' + task.id, {})
            if saved.get('candidate', {}).get('id') != preparations[task.id]:
                raise StateConflict('Preparation consumer changed before its batch tail')
            key = 'candidate-environment-prerequisite/' + preparations[task.id]
            context = self.store.get(rid, key + '/task-review-input')['context']
            finish_anchor(self, rid, task, plan, saved, context, integration)
        if snapshot(self, integration, scene['head']) != scene:
            raise StateConflict('Preparation integration changed before leaving its batch tail')

    async def _observed_task(self, rid, task, base, plan, context):
        try:
            from .output_limit_recovery import Incident
            with Incident(self.store, rid).task(task.id, self.sandbox):
                return await self._task(rid, task, base, plan, context)
        except EnvironmentCommandError as exc:
            # Persist every task before aggregation. The shared waiting consumer
            # may admit a fully bound unknown npm failure to read-only diagnosis.
            if isinstance(exc, DependencyResolutionError) or exc.evidence.get("authority") != "external_command_observation":
                raise
            from .candidate_environment_prerequisite import task_boundary
            saved = self.store.get(rid, "develop/task/" + task.id, {})
            boundary = task_boundary(exc, task, plan, base, saved,
                self.store.get(rid, "task_state/" + task.id, {}))
            requirement = boundary.requirement
            identity = digest([boundary.reason_code, boundary.phase, requirement.model_dump()])
            observation = {"version": 1, "identity": identity, "reason_code": boundary.reason_code,
                           "phase": boundary.phase, "requirement": requirement.model_dump()}
            queued = self._environment_waits(rid)
            queued[identity] = observation
            # No await between catching and persisting: aggregation/cancellation
            # must not discard another task's independently observed failure.
            self.store.checkpoints(rid, {"environment/prerequisite-queue": queued,
                "environment/prerequisite-observations/" + identity: observation})
            raise boundary from exc

    def _task_progress(self, rid, task, saved, *, checked=False, approved=False):
        owner = task.origin_id or task.id
        counters = self.store.get(rid, "rounds/" + owner, {"round": 0})
        token = saved.get("observation_id", ["implementation", owner, counters["round"]])
        observation = self.store.get(rid, "replanning/evidence/task/" + owner) if checked else None
        phase = "checks" if checked else "environment" if saved.get("environment_error") else (
            "candidate" if saved.get("candidate_error") else "proposal")
        atomic_progress = saved.get("legacy_report_author") or saved.get("plan_recheck") or saved.get("pending_baseline") or saved.get("failed_generator_repair") and checked
        receipt_context = ({"consumer": saved, "legacy_report_author": saved["legacy_report_author"]}
            if saved.get("legacy_report_author") else {"consumer": saved, "pending_baseline": saved["pending_baseline"]}
            if saved.get("pending_baseline") else {"failure": saved["failed_repair_failure"], "consumer": saved}
            if saved.get("failed_repair_failure") else {"consumer": saved}
            if saved.get("failed_generator_repair") else None)
        progress_publication, progress_replay = None, None
        if approved and saved.get("plan_recheck"):
            from .delivery_design_reentry import task_progress_publication
            selected = task_progress_publication(self, rid, task, saved)
            if selected is not None:
                progress_publication, progress_replay, observation = selected
        progress = self.convergence.observe(rid, owner, token, observation, approved=approved, phase=phase,
            **({"publication": progress_publication, "replay": progress_replay} if progress_publication is not None else {}),
            **({"budget": counters, **({"receipt_context": {"failure": saved["plan_recheck_failure"],
                "consumer": saved}} if saved.get("plan_recheck_failure") else
                {"receipt_context": receipt_context} if receipt_context else {})} if atomic_progress else {}))
        if not atomic_progress:
            self.store.checkpoint(rid, "rounds/" + owner, {**counters, "stalled": progress.get("stalled", 0)})
        return progress

    def _task_failure(self, rid, task, saved, *, kind=None, step="checks", proposal=None, verification_error=None,
                      record_outcome=True):
        from .task_feedback import failure_input
        feedback = saved.get("feedback", {})
        current = saved if any(k in saved for k in ("checks", "review", "environment_error", "candidate_error")) else feedback
        evidence = {k: current.get(k) for k in
                    ("checks", "review", "environment_error", "candidate_error")}
        if current.get("recording_review"):
            evidence["recording_review"] = current["recording_review"]
        if current.get("environment_failure"):
            evidence["environment_failure"] = current["environment_failure"]
        evidence["checks"] = evidence["checks"] or []
        evidence["task"] = task.model_dump()
        evidence.update(failure_input(self, rid, task, saved))
        if verification_error is not None:
            evidence["verification_error"] = verification_error
        if kind is None:
            kind = ("integration" if feedback.get("baseline_refresh", {}).get("retained_candidate") else
                    "environment" if evidence["environment_error"] else "proposal" if evidence["candidate_error"]
                    else "review" if evidence["review"] and not evidence["review"].get("approved") else "checks")
        if kind == "integration":
            evidence["baseline_refresh"] = feedback["baseline_refresh"]
        if record_outcome:
            self.recovery_policy.task_outcome(rid, saved, task.id, {"status": "failed", "kind": kind,
                "evidence": "develop/task/" + task.id, "observation": digest(evidence)})
        return FailureRecord.create(kind=kind, component="implementation", origin_id=task.origin_id or task.id,
            task_id=task.id, step=step, obligations=task.requirement_ids, evidence_refs=["develop/task/" + task.id],
            evidence=evidence, proposal=proposal or {})

    def _require_task_evidence(self, rid, task, saved, commands, checks, work, environment):
        production = {}
        failure = self._verification_problem(rid, commands, checks, work, environment, phase="task",
                                             task=task, expected_source=saved.get("source_hash"), production_out=production)
        if failure is None:
            return self._verification_observation(commands, checks, environment, production)
        # Verification drift is a new evidence observation, not an implementation
        # defect or implicit permission to accept a stale review.
        saved["phase"] = "reverify"
        state_key = "task_state/" + task.id
        state = self.store.get(rid, state_key, {})
        self.store.checkpoints(rid, {"develop/task/" + task.id: saved,
            state_key: {**state, "evidence": "stale"}})
        task_failure = self._task_failure(rid, task, saved,
            kind="contract" if failure.kind == "contract" else "evidence", step="verification_inputs",
            verification_error=failure.evidence["verification_error"])
        raise RecoveryNeeded(task_failure.model_copy(update={
            "reason_code": failure.reason_code, "evidence": {**task_failure.evidence, **failure.evidence}}))

    def _verification_problem(self, rid, commands, checks, work, environment, *, phase, task=None, expected_source=None, production_out=None,
                              publish=True):
        """Shared gate assessment. Stage adapters own the recovery dispatch, never its classification."""
        reuse = reusable(commands, checks, work, environment, self.artifacts)
        source = tree_hash(work)
        if (expected_source and source != expected_source
                or any(row.source_hash and row.source_hash != source for row in checks)):
            raise StateConflict("Verified task source changed; preserve the candidate and user edits"
                                if task else "Verified candidate source changed; preserve the candidate and user edits", phase=phase)
        if reuse.allowed:
            from .check_production import ProductionGap, observe
            from .evidence import EvidenceIssue, ReuseDecision
            try:
                production = observe(lambda key: self.store.get(rid, key), commands, checks, work, environment,
                                     self.artifacts, task=task, phase=phase)
                if production_out is not None and production is not None:
                    production_out["check_production"] = production
                return None
            except ProductionGap as exc:
                reuse = ReuseDecision(False, str(exc), (EvidenceIssue("check_production_gap", -1, ".", (), exc.kind),))
        evidence = {"commands": [c.model_dump() for c in commands], "checks": [c.model_dump() for c in checks],
                    "verification_error": reuse.reason, "verification_assessment": reuse.record()}
        key = "develop/task/" + task.id if task else "verify/checks"
        previous_review = self.store.get(rid, "develop/task/" + task.id, {}).get("review") if task else self.store.get(rid, "verify/review")
        history = {"phase": phase, **evidence, "review": previous_review}
        updates = {f"recovery/verification-history/{task.id if task else phase}/{digest(history)}": history}
        if not task and phase not in {"runtime", "completion"}:
            updates.update({"verify/checks": evidence["checks"], "verify/identity": None, "verify/review_identity": None,
                            "verify/review": None})
        if publish:
            self.store.checkpoints(rid, updates)
            self.store.event(rid, "evidence.invalidated", {"phase": phase, **reuse.record()})
        code = reuse.issues[0].code if reuse.issues else "evidence_unavailable"
        return FailureRecord.create(kind=("contract" if any(i.category == "contract" for i in reuse.issues) else
            "checks" if reuse.issues and all(i.category == "checks" for i in reuse.issues) else "evidence"),
            component="verification", origin_id=(task.origin_id or task.id) if task else "final", task_id=task.id if task else "",
            step="verification_inputs", phase=phase, reason_code=code,
            obligations=task.requirement_ids if task else [digest(c.model_dump()) for c in commands], evidence_refs=[key], evidence=evidence)

    def _require_candidate_evidence(self, rid, commands, checks, work, environment, *, phase, expected_source=None):
        production = {}
        failure = self._verification_problem(rid, commands, checks, work, environment,
                                             phase=phase, expected_source=expected_source, production_out=production)
        if failure:
            raise RecoveryNeeded(failure)
        return self._verification_observation(commands, checks, environment, production)

    @staticmethod
    def _verification_observation(commands, checks, environment, production=None):
        """Present only the successful gate assessment just performed by the caller.

        This is an observation, not a reusable permit or an independent approval.
        Gate entry and post-review checks still use reusable() against real inputs.
        """
        return {"version": 1, "status": "valid_at_gate_entry", **(production or {}),
                "source_hash": checks[0].source_hash,
                "environment_hash": environment.fingerprint,
                "commands_hash": digest([command.model_dump() for command in commands]),
                "checks_hash": digest([check.model_dump() for check in checks]),
                "generated_outputs": [{"command_index": index, "command_hash": check.command_hash,
                                       "outputs": dict(check.generated_outputs)}
                                      for index, check in enumerate(checks) if check.generated_outputs],
                "scope": "Controller validated the supplied checks against current execution inputs, environment, "
                         "reports and generated outputs. This does not approve implementation semantics or "
                         "replace required browser evidence. All acceptance gates revalidate before advancing."}

    def _final_progress(self, rid, plan, token, *, frontend=False, visuals=(), approved=False, complete_action=True):
        observation = self.store.get(rid, "replanning/evidence/final-checks", {})
        if frontend and plan.preview:
            browser = browser_criteria(plan.preview.actions, visuals)
            observation = {**observation, "criteria": {**observation.get("criteria", {}), **browser},
                "progress_criteria": {**observation.get("progress_criteria", observation.get("criteria", {})), **browser}}
        self.convergence.observe(rid, "final", ["final", token], observation, approved=approved)
        if not complete_action:
            return  # Candidate owner commits the result, permit and cycle together.
        permit = self.store.get(rid, "recovery/final-action")
        if permit:
            outcome = {"status": "verified" if approved else "unpassed", "observation": ["final", token],
                       "evidence": "verify/checks"}
            self.recovery_policy.complete(rid, permit, outcome)
            record = self.store.get(rid, permit, {})
            cycle_key = "recovery/cycles/" + record.get("cycle_id", "")
            cycle = self.store.get(rid, cycle_key)
            if cycle:
                self.store.checkpoint(rid, cycle_key, {**cycle, "phase": "completed", "outcomes": outcome})
            self.store.checkpoint(rid, "recovery/final-action", None)

    async def _task(self, rid, task, base, plan, context):
        from .authoring import (
            approval_reassessment,
            build_reassessment,
            persisted_legacy_task,
            retained_legacy_inspection,
        )
        from .output_limit_recovery import Incident
        operation = "develop/task/" + task.id
        saved = self.store.get(rid, operation, {})
        from .candidate_preparation_success import entry as preparation_entry
        preparation = preparation_entry(self, rid, task, plan, saved, context)
        if preparation is not None:
            return preparation
        incident = Incident(self.store, rid)
        if incident.active():
            from .models import strict_schema
            request = incident.require_active()["request"]
            if (request["task_id"] != task.id or request["operation"] != operation
                    or request["origin_id"] != (task.origin_id or task.id)
                    or request["task_spec_hash"] != digest(task.model_dump())
                    or request["schema_hash"] != digest(strict_schema(ImplementationResult))
                    or saved.get("output_protocol") is not None
                    or saved.get("workspace") != request["workspace"]):
                raise incident.stop("task_entry_outside_persisted_incident")
            return await self._legacy_task(rid, task, base, plan, context)
        if saved.get("recovery_permit") and saved.get("phase") in {"pending", "rejected"}:
            from .task_authority import plan_reassessment
            reassessment = plan_reassessment(self, rid, task, saved)
            if reassessment is not None:
                raise RecoveryNeeded(reassessment)
        if saved.get("final_task_repair"):
            from .final_task_repair import accepted_task
            accepted = accepted_task(self, rid, task, saved, base, plan)
            if accepted is not None:
                return accepted
        if saved.get('generator_inspection_success'):
            from .candidate_task_handoff import accepted_task
            accepted = accepted_task(self, rid, task, saved, base, plan)
            if accepted is not None:
                return accepted
        if (saved.get("output_protocol") == "workspace-files-v1" and saved.get("candidate_reaudit")
                and saved.get("phase") == "reaudit"):
            from .task_reaudits import complete
            return await complete(self, rid, task, saved, base, plan, context)
        if (saved.get("output_protocol") == "workspace-files-v1" and saved.get("candidate_reaudit_receipt")
                and saved.get("phase") == "accepted" and not saved.get("candidate_recheck")):
            from .task_reaudits import require_completed
            require_completed(self, rid, task, saved, base=base)
            return saved["commit"]
        continuation = approval_reassessment(self, rid, task, base, plan, saved)
        if continuation is not None:
            return await self._candidate_task(rid, task, base, plan, context, legacy_reassessment=continuation)
        if (not saved.get("output_protocol") and saved.get("feedback", {}).get("controller_recheck")
                and "verification_contract" not in saved["feedback"]["controller_recheck"]):
            from .legacy_report_author import reserve
            reserve(self, rid, task, base, plan, saved, context)
            return await self._candidate_task(rid, task, base, plan, context)
        continuation = build_reassessment(self, rid, task, base, plan, saved)
        if continuation is not None:
            return await self._candidate_task(rid, task, base, plan, context, legacy_reassessment=continuation)
        from .legacy_successor_inspection import eligible as legacy_successor
        from .legacy_successor_inspection import execute as inspect_legacy_successor
        if legacy_successor(saved):
            return await inspect_legacy_successor(self, rid, task, base, plan, context, saved)
        if retained_legacy_inspection(self, rid, task, plan, saved):
            return await self._legacy_task(rid, task, base, plan, context)
        from .legacy_inspection import admit as admit_legacy_inspection
        if admit_legacy_inspection(self, rid, task, plan, saved, base):
            return await self._legacy_task(rid, task, base, plan, context)
        if (saved.get("phase") == "rejected" and "output_protocol" not in saved
                and saved.get("workspace") and not saved.get("candidate")):
            if not self.recovery_policy.task_authorized(rid, saved, task):
                permit = self.store.get(rid, saved.get("recovery_permit", ""), {})
                if saved.get("recovery_permit") and permit.get("phase") != "completed":
                    raise StateConflict("Rejected historical task lost its exact current permission; preserve the unconsumed action")
                if not saved.get("source_hash") or tree_hash(Path(saved["workspace"])) != saved["source_hash"]:
                    raise StateConflict("Rejected historical source changed; preserve it before a new recovery decision")
                # A terminal historical permit is evidence, never permission for
                # the next writer. Obtain a new decision before capturing its input.
                raise RecoveryNeeded(self._task_failure(rid, task, saved, record_outcome=False))
            from .legacy_source import task_initialization
            initialized = saved.get("baseline_initialization") or task_initialization(self, rid, task, plan, saved, base)
            from .candidate_workspace import CandidateSpec
            self.authoring.candidates.require_initialization(CandidateSpec(run=rid, operation=operation,
                stage="implement", purpose="task_repair", task=task.id, origin=task.origin_id or task.id,
                generation=self.store.get(rid, "rounds/" + (task.origin_id or task.id), {"round": 0})["round"] + 1,
                allowed_paths=task.allowed_paths, permits=[saved["recovery_permit"]],
                sensitive_paths=self.config.load().sensitive_paths,
                contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())}), base, None, initialized)
            self.store.checkpoint(rid, operation, {**saved, "baseline_initialization": initialized})
            return await self._candidate_task(rid, task, base, plan, context)
        if persisted_legacy_task(self.store, rid, task, saved):
            return await self._legacy_task(rid, task, base, plan, context)
        return await self._candidate_task(rid, task, base, plan, context)

    async def _candidate_intake(self, rid, integration, context, *, operation="clarify"):
        from . import intake_contract, intake_edits, intake_evidence, intake_interruption, intake_matrix, intake_scope
        from .candidate_workspace import CandidateRef, CandidateSpec
        from .models import IntakeMetadata
        from .candidate_preparation import ordinary_source
        from .skill_candidates import CONTRACT
        candidates, key = self.authoring.candidates, "candidate/clarify"
        pending = self.store.get(rid, key, {})
        if pending and pending.get("anchor_successor") and pending["phase"] == "authoring":
            from .clarify_anchor_recovery import require_intake
            require_intake(self.store, rid, pending, integration, context, operation)
        legacy = self.store.get(rid, "invocation/" + operation, {})
        if (not pending and isinstance(legacy.get("result", {}).get("document"), str)
                and not self.store.get(rid, "candidate/clarify-legacy-consumed/" + digest(legacy))):
            return await self._invoke("clarify", context, IntakeResult, integration, rid, operation,
                                      interactive_retry=False, _persisted_only=True)
        identity = digest([context, self.authority.identity(rid)])
        interrupted = None
        edit_base = None
        parent = None
        if pending and pending.get("input") != identity:
            current_sources = self.authority.identity(rid)
            answer_transition = (pending.get("phase") in {"sealed", "accepted"} and pending.get("metadata")
                and pending.get("authority_sources", {}).get("capture") == current_sources["capture"]
                and pending.get("authority_sources", {}).get("authority/submitted-answers") != current_sources["authority/submitted-answers"])
            if (pending.get("phase") not in {"answered", "review_rejected"} and not answer_transition
                    or pending.get("baseline_hash") != tree_hash(integration)
                    or pending.get("base") != git(integration, "rev-parse", "HEAD")):
                raise StateConflict("Clarification inputs changed outside a completed question/review transition")
            self.store.checkpoint(rid, "candidate/clarify-history/" + digest(pending), pending)
            parent = pending["candidate"]
            pending = {}
        elif (pending and operation == "clarify" and isinstance(self.agent, ProviderRouter)
              and pending.get("phase") == "authoring" and not pending.get("anchor_successor")
              and pending["spec"]["contracts"].get("intake_evidence") == intake_contract.VERSION):
            with self.store.connect() as db:
                interrupted = intake_interruption.inspect(self, rid, pending, db)
            if interrupted:
                if (pending["integration"] != str(integration) or pending["baseline_hash"] != tree_hash(integration)
                        or pending["base"] != git(integration, "rev-parse", "HEAD")):
                    raise StateConflict("需求编写中断后，项目基线发生了变化。")
                parent, pending = pending["parent"], {}
        if not pending:
            sequence = self.store.get(rid, "author-sequence/clarify", 0) + 1
            path = f"docs/requirements/{rid}.md"
            product_review = operation == "clarify" and isinstance(self.agent, ProviderRouter)
            edit_base = intake_edits.base_for(self, rid, parent, context) if product_review else None
            matrix = {}
            if product_review and (not edit_base or intake_matrix.KEY in edit_base):
                matrix[intake_scope.FOCUS] = intake_scope.VERSION
                matrix[intake_matrix.KEY] = (edit_base[intake_matrix.KEY] if edit_base else
                                            digest(intake_matrix.baseline(context)))
            spec = CandidateSpec.for_run(self.store, run=rid, operation=operation, stage="clarify",
                purpose="clarification_reentry" if operation != "clarify" else "specification",
                generation=sequence, allowed_paths=[path], generated_paths=[path],
                sensitive_paths=self.config.load().sensitive_paths,
                contracts={"authority": digest(self.authority.identity(rid)), "input": digest(context.get("raw_requirements")),
                           "acceptance_schedule": ACCEPTANCE_VERSION,
                           **matrix,
                           **({intake_edits.KEY: digest(edit_base)} if edit_base else {}),
                           **({"intake_evidence": intake_contract.VERSION} if product_review else
                              {"intake_evidence": intake_evidence.VERSION, "intake_crosscheck": intake_evidence.CROSSCHECK})})
            if CONTRACT in spec.contracts:
                ordinary_source(self.store.root, rid)
            base = self.workspaces.checkpoint(integration, f"refs/aa2/{rid}/stage-input/clarify", "aa2: accepted clarification inputs")
            pending = {"output_protocol": "workspace-files-v1", "input": identity, "request": context,
                "spec": spec.model_dump(), "base": base, "baseline_hash": tree_hash(integration),
                "integration": str(integration), "authority_sources": self.authority.identity(rid),
                "parent": parent, "phase": "authoring"}
            if edit_base:
                pending["request"] = {**context, intake_edits.BASE: edit_base}
            if reset := intake_evidence.reset_history(self.store, rid, pending):
                pending["review_reset"] = reset
            if interrupted:
                intake_interruption.publish(self, rid, interrupted, pending)
            else:
                self.store.checkpoints(rid, {key: pending, "author-sequence/clarify": sequence})
        if pending.get("output_protocol") != "workspace-files-v1":
            raise StateConflict("Unknown clarification candidate protocol")
        sealed = pending["phase"] in {"sealed", "answered", "review_rejected", "accepted"}
        if not sealed and not pending.get("metadata"):
            if intake_edits.KEY in pending["spec"]["contracts"] and edit_base is None:
                edit_base = intake_edits.base_for(self, rid, pending["parent"], context)
                if not edit_base or pending["request"] != {**context, intake_edits.BASE: edit_base}:
                    raise StateConflict("需求修订与已核实的原始草稿不一致。")
            outcome = await self.authoring.generate(CandidateSpec.model_validate(pending["spec"]), pending["base"],
                pending["request"], parent=CandidateRef.model_validate(pending["parent"]) if pending.get("parent") else None)
            authored = outcome.metadata
            try:
                if intake_edits.KEY in pending["spec"]["contracts"]:
                    authored = intake_edits.materialize(edit_base, authored, allow_appends=(
                        pending["spec"]["contracts"].get(intake_scope.FOCUS) == intake_scope.VERSION))
                elif isinstance(authored, intake_matrix.MappedIntake):
                    authored = intake_matrix.materialize(intake_matrix.bind(context, pending["spec"]["contracts"]), authored)
            except ValueError as exc:
                raise Replan("clarify", str(exc)) from exc
            pending.update(candidate=outcome.candidate_ref.model_dump(), metadata=authored.model_dump(), phase="authored")
            self.store.checkpoint(rid, key, pending)
        metadata = IntakeMetadata.model_validate(pending["metadata"])
        if intake_matrix.KEY in pending["spec"]["contracts"] and not metadata.questions:
            rows = intake_matrix.bind(context, pending["spec"]["contracts"])
            try:
                intake_matrix.require_preserved(rows, metadata.acceptance_schedule or [])
            except ValueError as exc:
                raise Replan("clarify", str(exc)) from exc
        if (metadata.acceptance_schedule is not None
                and pending["spec"]["contracts"].get("acceptance_schedule") != ACCEPTANCE_VERSION):
            raise StateConflict("This requirements candidate has no reservation for a new acceptance schedule")
        if sealed:
            ref = CandidateRef.model_validate(pending["candidate"])
            candidates.verify_seal(ref, ref.seal)
            return metadata
        if ProjectProfile.detect(integration, self.config.load().project_profile).has_frontend:
            metadata.frontend = True
        try:
            validate_brief(metadata.model_dump(), context.get("raw_requirements", ""),
                           context.get("submitted_answers", []), required=not metadata.questions)
        except InvalidStructuredResponse as exc:
            # The completed author and its sealed source remain available to replan history.
            raise Replan("clarify", str(exc)) from exc
        ref = CandidateRef.model_validate(pending["candidate"])
        lifecycle = self.store.get(rid, candidates._key(ref.id))
        current = CandidateRef.model_validate(lifecycle["ref"])
        if lifecycle["status"] == "AUTHOR_SEALED":
            candidates.precheck(current)
        path = f"docs/requirements/{rid}.md"
        if not metadata.questions and metadata.requirements:
            entry = self.artifacts.json(ref.seal)["entries"].get(path)
            if not entry or entry["kind"] != "file":
                raise StateConflict("Clarification author did not create its actual requirement document")
            body = self.artifacts.bytes(entry["object"]).decode("utf-8")
            if pending["spec"]["contracts"].get("acceptance_schedule") == ACCEPTANCE_VERSION:
                sources = {"input": context.get("raw_requirements", ""), "specification": body,
                           **{"answer:" + a["id"]: a["answer"] for a in self.store.submitted_answers(rid)}}
                try:
                    validate_schedule(metadata.acceptance_schedule or [], [r.model_dump() for r in metadata.requirements], sources)
                except ValueError as exc:
                    raise Replan("clarify", str(exc)) from exc
            start, end = "<!-- aa2:acceptance:start -->", "<!-- aa2:acceptance:end -->"
            if start in body or end in body:
                if body.count(start) != 1 or body.count(end) != 1 or body.index(start) > body.index(end):
                    raise StateConflict("Requirement document has an ambiguous controller annotation boundary")
                body = body[:body.index(start)] + body[body.index(end) + len(end):]
            acceptance = "\n\n".join(f"### {row.id}: {row.description}\n" + "\n".join(f"- {item}" for item in row.acceptance)
                                      for row in metadata.requirements)
            captured = self.store.get(rid, "capture")
            annotated = (body.rstrip() + "\n\n" + start + "\n## 验收条目\n\n" + acceptance
                         + f"\n\n原始输入指纹：`{captured.get('hash', captured['artifact']['hash'])}`\n" + end + "\n")
            ref, _ = candidates.derive_text(ref, generator="requirement-annotations", version="1", path=path, text=annotated)
            metadata.document_refs = [candidates.document(ref, path).model_dump()]
        metadata.output_protocol = "workspace-files-v1"
        pending.update(candidate=ref.model_dump(), metadata=metadata.model_dump(), phase="sealed")
        self.store.checkpoint(rid, key, pending)
        return metadata

    async def _candidate_intake_review(self, rid, result, context, turn):
        from . import coverage_rereview
        from .candidate_workspace import CandidateRef, WorkspaceAccess, execution_scope, source_identity_scope
        candidates = self.authoring.candidates
        pending = self.store.get(rid, "candidate/clarify", {})
        if pending.get("metadata") != result.model_dump():
            raise StateConflict("Clarification review lost its exact candidate metadata")
        self._require_intake_binding(rid, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        data = candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            candidates.verify_seal(ref, ref.seal)
            if data["status"] == "PRECHECKED":
                await self.authoring.review_protection(ref, context)
            from .ordinary_provider_ticket import coverage_source
            if isinstance(self.agent, ProviderRouter) or pending.get("anchor_successor"):
                # An ordinary receipt belongs to the sealed writer generation.
                # Re-entering the clarification loop resets the transient turn,
                # but cannot give a new source the previous review's operation.
                generation = data["spec"].get("generation")
                if pending.get("spec") != data["spec"] or type(generation) is not int or generation < 1:
                    raise StateConflict("Clarification review lost its exact author generation")
                turn = generation - 1  # Preserve coverage-review/0 for the original generation.
            operation = f"coverage-review/{turn}"
            request = self._coverage_request(context, result.model_dump(), ref)
            access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
            if (isinstance(self.agent, ProviderRouter) and pending["spec"]["contracts"].get("intake_plan")
                    and not coverage_rereview.active_for_intake(self.store, rid, pending)):
                from .intake_transition import prepare
                operation = prepare(self, rid, pending, request, Path(ref.source), operation, access)
            with coverage_source(self.store, ref, operation):
                review = await self._invoke("coverage_review", request,
                    ReviewResult, Path(ref.source), rid, operation, fresh=True, interactive_retry=False,
                    workspace_access=access)
            self._require_intake_binding(rid, pending)
            if review.approved and pending["spec"]["contracts"].get("intake_plan") and not operation.endswith("/product"):
                from . import intake_progress
                intake_progress.record(self, rid, review.model_dump())
            pending.update(review=review.model_dump(), phase="sealed" if review.approved else "review_rejected")
            self.store.checkpoint(rid, "candidate/clarify", pending)
            recovery = coverage_rereview.active_for_intake(self.store, rid, pending)
            if recovery and self.store.get(rid, "control/cancel"):
                raise coverage_rereview.Paused("Cancellation blocks intake of the authorized coverage verdict.")
            commands = self._intake_coverage_commands(result, self.config.load())
            if review.approved and commands and (recovery or not candidates.record(ref).get("acceptance")):
                if recovery:
                    pending["coverage_execution"] = coverage_rereview.reuse_checks(self, rid, pending, recovery)
                else:
                    prepared, environment = await self._candidate_environment(ref, rid, None, context, coverage_commands=commands)
                    if prepared != ref:
                        raise StateConflict("Coverage source generation requires a new bound independent coverage review")
                    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
                    with execution_scope(binding, candidates):
                        checks = await self._run_checks(rid, commands, Path(ref.source), environment)
                    pending["coverage_execution"] = {"binding": binding.model_dump(), "checks": [row.model_dump() for row in checks],
                        "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
                            "resolution": environment.resolution, "candidate_source": environment.candidate_source}}
                self.store.checkpoint(rid, "candidate/clarify", pending)
                self._require_intake_binding(rid, pending)
            if review.approved and not candidates.record(ref).get("acceptance"):
                self.authority.acceptance(rid, "clarify", result.model_dump(), review)
                candidates.retain_gate(ref, "coverage_review", [self.artifacts.put(review.model_dump(), "review")], passed=True)
                candidates.accept(ref, result.model_dump())
            if review.approved:
                commit = self.workspaces.accept_candidate(candidates, ref, candidates.record(ref)["acceptance"], "aa2: accepted requirements")
                self.store.checkpoint(rid, "candidate/clarify", {**pending, "phase": "accepted", "commit": commit})
            return review

    def _coverage_request(self, context, metadata, ref):
        return {**context, "assessment": metadata, "candidate_seal": ref.seal,
                "project": self.contexts.build(Path(ref.source))}

    @staticmethod
    def _intake_coverage_commands(result, config):
        if result.coverage and all(row.status == "satisfied" for row in result.coverage):
            return result.verification or config.verification
        return result.verification if any(row.status == "unknown" for row in result.coverage) else []

    @staticmethod
    def _coverage_environment_contract(commands):
        return digest({"purpose": "existing_coverage", "commands": [command.model_dump() for command in commands]})

    def _require_intake_binding(self, rid, pending):
        from .candidate_workspace import CandidateRef
        if pending.get("authority_sources") != self.authority.identity(rid):
            raise StateConflict("Clarification authority, specification or submitted answers changed; retain the stale candidate")
        integration = Path(pending["integration"])
        if (tree_hash(integration) != pending["baseline_hash"]
                or git(integration, "rev-parse", "HEAD") != pending["base"]):
            raise StateConflict("Clarification accepted source baseline changed; preserve both source versions")
        ref = CandidateRef.model_validate(pending["candidate"])
        self.authoring.candidates.verify_seal(ref, ref.seal)

    def _publish_intake(self, rid, result, review, updates, *, rebuilding=False):
        from . import coverage_rereview
        from .candidate_workspace import CandidateRef, source_identity_scope
        pending = self.store.get(rid, "candidate/clarify", {})
        self._require_intake_binding(rid, pending)
        if pending.get("metadata") != result.model_dump() or pending.get("review") != review.model_dump():
            raise StateConflict("Clarification publication does not match its reviewed metadata")
        ref = CandidateRef.model_validate(pending["candidate"])
        data = self.authoring.candidates.record(ref)
        authorization = coverage_rereview.active_for_intake(self.store, rid, pending)
        publication = coverage_rereview.finish(self, rid, pending, review, authorization, "approved") if authorization else None
        options = {"publication": publication} if publication is not None else {}
        if rebuilding:
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                self.authority.commit(rid, "clarify", result.model_dump(), review, updates, Path(ref.source), **options)
        else:
            self.store.publish_candidate_stage(rid, "clarify", pending, data, pending["authority_sources"], updates,
                **options)
        if authorization:
            raise coverage_rereview.Paused("The coverage re-review passed the clarification gate. The accepted intake is retained.")

    def _intake_checks(self, rid, commands):
        pending = self.store.get(rid, "candidate/clarify", {})
        return self._validate_intake_checks(rid, commands, pending.get("coverage_execution"), record=True)

    def _validate_intake_checks(self, rid, commands, saved, *, expected_candidate=None, record=False,
                                require_pass=False):
        from .candidate_workspace import ExecutionBinding, execution_scope
        from .environment import Environment
        from .evidence import assess_observation
        if not saved:
            raise StateConflict("Metadata coverage has no same-candidate formal observation")
        binding = ExecutionBinding.model_validate(saved["binding"])
        candidates = self.authoring.candidates
        data = candidates.record(binding.candidate)
        candidates.verify_seal(binding.candidate, binding.seal)
        if (expected_candidate is not None and binding.candidate != expected_candidate
                or data.get("execution_gate") != binding.gate or binding.commands != [c.model_dump() for c in commands]
                or candidates.execution_inputs(binding.candidate, binding.mounts) != binding.input_identities):
            raise StateConflict("Existing-coverage execution inputs changed")
        raw = saved["environment"]
        environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
        if not self.environments.valid(environment.prefix, environment.fingerprint):
            raise StateConflict("Coverage environment changed after its formal observation")
        checks = [CheckResult.model_validate(row) for row in saved["checks"]]
        with execution_scope(binding, candidates):
            work = Path(binding.candidate.source)
            if len(commands) != len(checks) or any(not row.valid or (require_pass and not row.passed)
                    for row in (assess_observation(command, check, work, environment, self.artifacts)
                                for command, check in zip(commands, checks))):
                raise StateConflict("Coverage observation is incomplete or no longer bound to its actual source")
            if record:
                self._replan_checks(rid, "coverage", commands, checks, work, environment)
        return checks

    def _handoff_intake(self, rid, integration, result):
        from .candidate_workspace import CandidateRef, DocumentRef
        from .safe_files import read_regular
        pending = self.store.get(rid, "candidate/clarify", {})
        if (pending.get("metadata") != result.model_dump() or pending.get("phase") != "accepted"
                or self.store.get(rid, "clarify") != result.model_dump()
                or not self.authority.accepted(rid, "clarify", result.model_dump())):
            raise StateConflict("Accepted specification lacks its exact candidate receipt")
        ref = CandidateRef.model_validate(pending["candidate"])
        self.authoring.candidates.verify_seal(ref, ref.seal)
        if not pending.get("integrated"):
            self.workspaces.handoff_candidate(self.authoring.candidates, ref, integration)
            pending["integrated"] = True
            self.store.checkpoint(rid, "candidate/clarify", pending)
        else:
            document = DocumentRef.model_validate(result.document_refs[0])
            expected = self.artifacts.bytes(document.object)
            try:
                actual = read_regular(integration / document.path, len(expected))
            except (OSError, ValueError) as exc:
                raise StateConflict("Accepted specification checkout changed") from exc
            if actual != expected or not self.workspaces.is_ancestor(pending["commit"], git(integration, "rev-parse", "HEAD")):
                raise StateConflict("Accepted specification checkout changed; preserve user edits")

    async def _candidate_research(self, rid, integration, context):
        from . import (
            research_capture_resume,
            research_dates,
            research_edits,
            research_gate,
            research_interruption,
            research_operations,
            research_report,
        )
        from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
        from .clause_migration import schedule
        from .models import DocumentMetadata
        from .research_acquisition import recovery_schema
        candidates, key = self.authoring.candidates, "candidate/provider_research"
        recovery = ResearchAcquisitionRecovery(self)
        pending = self.store.get(rid, key, {})
        sources = self.authority.identity(rid)
        upstream = {name: sources[name] for name in ("capture", "clarify", "clarify_context", "authority/submitted-answers")}
        pending = research_capture_resume.resume(self, rid, integration, pending)
        pending = await research_interruption.resume(self, rid, integration, pending)
        parent, followup = None, 0
        if pending.get("phase") == "answered":
            if pending.get("followup", 0) >= 1:
                raise StateConflict("Research still has unresolved product questions; retain both author candidates")
            if (pending["base"] != git(integration, "rev-parse", "HEAD")
                    or pending["baseline_hash"] != tree_hash(integration)
                    or any(pending["upstream_sources"][name] != upstream[name] for name in upstream if name != "authority/submitted-answers")):
                raise StateConflict("Research inputs changed beyond the answered product question")
            self.store.checkpoint(rid, "candidate/research-history/" + digest(pending), pending)
            parent, followup, context = pending["candidate"], 1, pending["followup_context"]
            pending = {}
        if not pending:
            recovery.prepare(rid)
            base = self.workspaces.checkpoint(integration, f"refs/aa2/{rid}/stage-input/research", "aa2: accepted research inputs")
            sequence = self.store.get(rid, "author-sequence/provider_research", 0) + 1
            ordinary = not recovery.active(rid)
            contracts = {"authority": digest(sources), "citation_policy": research_dates.VERSION}
            managed = research_edits.managed(self.agent)
            if managed:
                contracts[research_report.FLOW] = research_report.CURRENT
            specification = self.store.get(rid, "clarify") or {}
            clauses = schedule(self.store, rid, specification, "research") or []
            if not ordinary:
                contracts["research_gaps"] = "research-gaps-v1"
                if any(c["owner"] == c["due"] == "provider_research" and c["evidence"] == "external"
                       for c in clauses):
                    contracts[research_gate.ACQUISITION] = research_gate.ACQUISITION_VERSION
            if ordinary or managed:
                generation = self.store.run(rid)["data"].get("replans", 0)
                context = {k: v for k, v in context.items() if k not in {
                    research_edits.BASE, research_operations.SCOPE, "research_revision", "retrieved_sources"}}
                context = {**context, **research_report.context_for_repair(
                    lambda name: self.store.get(rid, name), generation, upstream)}
                contracts["research_report"] = research_report.VERSION
                scope = research_operations.research_scope(specification, clauses)
                if scope:
                    context[research_operations.SCOPE] = scope
                    contracts[research_operations.SCOPE] = digest(scope)
                    contracts[research_gate.KEY] = research_gate.VERSION
                    if managed and not parent:
                        parent = research_edits.reserve(self, rid, generation, upstream, base, scope, context, contracts)
            spec = CandidateSpec.for_run(self.store, run=rid, operation="provider_research", stage="provider_research",
                purpose="research" if ordinary else "research_recovery", generation=sequence,
                allowed_paths=[research_report.PATH], generated_paths=[research_report.PATH] if ordinary or managed else [],
                sensitive_paths=self.config.load().sensitive_paths,
                contracts=contracts)
            pending = {"output_protocol": "workspace-files-v1", "spec": spec.model_dump(), "base": base,
                "baseline_hash": tree_hash(integration), "integration": str(integration), "request": context,
                "authority_sources": sources, "upstream_sources": upstream, "parent": parent, "followup": followup}
            self.store.checkpoints(rid, {key: pending, "author-sequence/provider_research": sequence})
        if (pending.get("output_protocol") != "workspace-files-v1" or pending.get("upstream_sources") != upstream
                or not pending.get("integrated") and pending.get("authority_sources") != sources):
            raise StateConflict("Research authority, specification or submitted answers changed; preserve its report")
        schema = DocumentMetadata
        if pending["spec"]["purpose"] == "research_recovery":
            if bool(pending.get("gap_review")) != ("research_followup" in pending.get("document", {})):
                raise StateConflict("调研补正记录与报告不匹配，已保留封存候选。", phase="provider_research")
            schema = recovery_schema(scoped=bool(research_operations.checked_scope(pending)),
                                     classified="research_followup" in pending.get("document", {}))
        elif pending.get("interrupted_draft") and "research_followup" in pending.get("document", {}):
            from .research_acquisition import ClassifiedDraftMetadata, ClassifiedScopedDraft
            schema = ClassifiedScopedDraft if research_operations.checked_scope(pending) else ClassifiedDraftMetadata
        elif research_operations.checked_scope(pending):
            schema = research_operations.ResearchOperationsMetadata
        if not pending.get("document"):
            outcome = await self.authoring.generate(CandidateSpec.model_validate(pending["spec"]), pending["base"], pending["request"],
                parent=CandidateRef.model_validate(pending["parent"]) if pending.get("parent") else None)
            ref = outcome.candidate_ref
            report_path = "docs/aa2/provider_research.md"
            has_report = report_path in candidates.verify_seal(ref, ref.seal).entries
            document = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [candidates.document(ref, report_path).model_dump()] if has_report else []})
            # Acquisition journals call this metadata slot 'document'. It holds
            # source references and sources, never a second report body.
            pending.update(candidate=ref.model_dump(), document=document.model_dump(), phase="sealed")
            self.store.checkpoint(rid, key, pending)
        if research_report.needs_appendix(pending) and not pending.get("integrated"):
            if research_operations.preflight(pending):
                raise Replan("provider_research", "有些接口的规则清单还没填全或缺少来源。",
                             diagnostic=research_operations.DIAGNOSTIC)
            pending = research_report.seal(self, rid, pending)
        if pending.get("capture_appendix"):
            research_report.collection_document(self.artifacts, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        document = schema.model_validate(pending["document"])
        validate_research_output(document.model_dump())
        data, work = candidates.record(ref), Path(ref.source)
        candidates.verify_seal(ref, ref.seal)
        if pending.get("integrated"):
            if recovery.active(rid):
                raise StateConflict("Accepted research cache cannot complete a different active acquisition episode")
            accepted = self.store.get(rid, "provider_research")
            if (not accepted or {k: v for k, v in accepted.items() if k != "verified_sources"} != document.model_dump()
                    or not self.authority.accepted(rid, "provider_research", accepted)):
                raise StateConflict("Research cache lost its exact independently accepted report")
            from .safe_files import read_regular
            expected = self.artifacts.bytes(document.document_refs[0]["object"])
            try:
                actual = read_regular(integration / "docs/aa2/provider_research.md", len(expected))
            except (OSError, ValueError) as exc:
                raise StateConflict("Accepted research report checkout changed") from exc
            if actual != expected:
                raise StateConflict("Accepted research report checkout changed")
            if (self.authority.author_scope(rid, "provider_research")["correction"]
                    or PlanReviewRecovery(self).requires_research_review(rid)):
                with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                    review = await self._review_research(rid, work, accepted, accepted.get("verified_sources", []), candidate=ref)
                    updates = {"provider_research": accepted,
                        **PlanReviewRecovery(self).accept_research(rid, accepted, review)}
                    receipt = {"version": 1, "candidate": ref.model_dump(), "review": review.model_dump(),
                               "authority_sources": sources, "artifact_hash": digest(accepted)}
                    updates["candidate/research-reaudit/" + digest(receipt)] = receipt
                    self.store.publish_candidate_stage(rid, "provider_research", pending, candidates.record(ref), sources, updates)
            return accepted
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] == "AUTHOR_SEALED":
                candidates.precheck(ref)
            if candidates.record(ref)["status"] == "PRECHECKED":
                await self.authoring.review_protection(ref, pending["request"])
            if self.authority.identity(rid) != pending["authority_sources"]:
                raise StateConflict("Research authority changed while its author was running")
            recovery.validate(rid, document)
            from .codex_project_scope import active as first_codex_project
            if first_codex_project(self.store,rid) and (document.questions or document.sources):
                raise PolicyViolation("First isolated Codex project cannot follow up or acquire external research")
            if document.questions:
                answer = await self._questions(rid, "provider_research", document.questions, digest(document.model_dump()))
                pending.update(phase="answered", followup_context={**pending["request"], "provider_research_answer": answer,
                    "previous_research": document.model_dump(), "submitted_answers": self.store.submitted_answers(rid)})
                self.store.checkpoint(rid, key, pending)
                return await self._candidate_research(rid, integration, context)
            recovery.prepare_wait(rid)
            recovery.validate(rid, document)
            if pending.get("citation_predecessor"):
                old = research_dates.predecessor(lambda k: self.store.get(rid, k), pending)
                if sorted(row.url for row in document.sources) != sorted(
                        row["url"] for row in old["draft"]["document"]["sources"]):
                    raise Replan("provider_research", "引用修订改变了研究资料范围，需要重新核对完整报告。")
            if getattr(document, "acquisition_resolution", None) and document.acquisition_resolution.status == "blocked":
                from .research_gaps import classify
                corrected = await classify(self, rid, recovery, pending, ref, document)
                if corrected is None:
                    recovery.block(rid, "Research could not find a useful permitted continuation.", document.model_dump())
                pending, document = corrected
                recovery.validate(rid, document)
            if "retrieved" not in pending:
                if self.authority.identity(rid) != pending["authority_sources"]:
                    raise StateConflict("Research authority changed before acquisition")
                replan_invalid_source_urls(pending["document"])
                service = self._research_service(rid)
                service.document_authorizations = tuple(self.config.load().research_document_authorizations)
                dispatch = recovery.dispatch_binding(rid, document)
                service.ledger = recovery.begin(rid, document, dispatch)
                try:
                    retrieved = await service.verify(document.sources)
                except BaseException as exc:
                    exc.acquisition_dispatch = dispatch
                    recording_error = getattr(exc, "acquisition_document_recording_error", None)
                    if recording_error is not None:
                        recovery.recording_failed(rid, document, exc, recording_error)
                    try:
                        recovery.observe(rid, document, exc, control=not isinstance(exc, Exception))
                    except (Replan, HumanIntervention) as observation_error:
                        if isinstance(exc, Exception):
                            raise
                        recovery.recording_failed(rid, document, exc, observation_error)
                    except Exception as observation_error:
                        recovery.recording_failed(rid, document, exc, observation_error)
                    raise
                pending["retrieved"] = retrieved
                self.store.checkpoint(rid, key, pending)
                if research_report.needs_appendix(pending):
                    return await self._candidate_research(rid, integration, context)
            if self.authority.identity(rid) != pending["authority_sources"]:
                raise StateConflict("Research authority changed during acquisition")
            retrieved = pending["retrieved"]
            try:
                review = await self._review_research(rid, work, document.model_dump(), retrieved, candidate=ref)
            except research_dates.CitationCorrection as exc:
                research_dates.reserve(self, rid, pending, exc.review)
            else:
                return self._accept_candidate_research(rid, integration, pending, ref, document.model_dump(), review, sources)
        return await self._candidate_research(rid, integration, context)

    def _accept_candidate_research(self, rid, integration, pending, ref, document, review, sources, *, rereview=None):
        candidates = self.authoring.candidates
        retrieved = pending["retrieved"]
        candidates.verify_seal(ref, ref.seal)
        stage_data = {**document, "verified_sources": [{k: v for k, v in row.items() if k != "excerpt"}
                                                       for row in retrieved]}
        updates = {"provider_research": stage_data, **PlanReviewRecovery(self).accept_research(rid, stage_data, review),
                   **ResearchAcquisitionRecovery(self).acceptance(rid, document, review, retrieved)}
        if rereview is not None:
            rereview.verify_acceptance(stage_data, review)
        data = candidates.record(ref)
        if not data.get("acceptance"):
            if rereview is None or not data.get("gates", {}).get("research_review"):
                candidates.retain_gate(ref, "research_review", [self.artifacts.put(review.model_dump(), "review"),
                    self.artifacts.put(retrieved, "research_retrieval_set")], passed=True)
            candidates.accept(ref, stage_data)
        commit = self.workspaces.accept_candidate(candidates, ref, candidates.record(ref)["acceptance"], "aa2: accepted research")
        self.workspaces.handoff_candidate(candidates, ref, integration)
        updates["candidate/provider_research"] = {**pending, "commit": commit, "review": review.model_dump(), "integrated": True}
        self.store.publish_candidate_stage(rid, "provider_research", pending, candidates.record(ref), sources, updates,
                                           **({"publication": rereview.finish} if rereview is not None else {}))
        return stage_data

    def _design_review_context(self, ref, document, context):
        return {**context, "review_kind": "design", "design": document.model_dump(),
            "design_documents": DesignDocuments(self).manifest(Path(ref.source)),
            "candidate_seal": ref.seal, "project": self.contexts.build(Path(ref.source))}

    async def _independent_design_review(self, rid, ref, document, context, operation, *, schema=ReviewResult):
        from .candidate_workspace import WorkspaceAccess
        return await self._invoke("review", self._design_review_context(ref, document, context), schema,
            Path(ref.source), rid, operation, fresh=True, interactive_retry=False,
            workspace_access=WorkspaceAccess(mode="read_only", purpose="design_review", candidate=ref, input_seal=ref.seal))

    def _design_marker(self, rid, base, context, sources, upstream, generation, *, reentry=None):
        from .candidate_workspace import CandidateSpec
        from .design_documents import DESIGN_SCOPES

        spec = CandidateSpec.for_run(self.store, run=rid, operation="design", stage="design", purpose="architecture",
            generation=generation, allowed_paths=DESIGN_SCOPES, sensitive_paths=self.config.load().sensitive_paths,
            contracts={"authority": digest(sources), "specification": digest(context["specification"]),
                       **({"corrected_design_reentry": reentry.receipt["sha256"]} if reentry is not None else {})})
        return {"output_protocol": "workspace-files-v1", "spec": spec.model_dump(), "base": base,
                "request": context, "authority_sources": sources, "upstream_sources": upstream}

    async def _candidate_design(self, rid, integration, context, *, reentry=None, preparation=None):
        from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
        from .design_documents import DESIGN_SCOPES
        from .design_rejection import capture as capture_design_rejection
        from .design_rejection import corrected_rejection_reason
        from .models import DocumentMetadata
        from .ordinary_coverage_recovery import verify_cached_design
        candidates = self.authoring.candidates
        key = "candidate/design"
        pending = self.store.get(rid, key, {})
        if reentry is None and (pending.get("spec", {}).get("contracts") or {}).get("corrected_design_reentry"):
            raise StateConflict("The operator-scoped architecture can only run to its recorded stop")
        sources = self.authority.identity(rid)
        upstream = {k: value for k, value in sources.items() if k not in {"design", "plan", "plan_revision/current"}}
        upstream["provider_research"] = digest(self.store.get(rid, "provider_research"))
        if not pending:
            if context["specification"] != self.store.get(rid, "clarify"):
                raise StateConflict("Design author context does not match the accepted specification")
            base = (reentry.quote["integration"]["head"] if reentry is not None else self.workspaces.checkpoint(
                integration, f"refs/aa2/{rid}/stage-input/design", "aa2: accepted design inputs"))
            pending = self._design_marker(rid, base, context, sources, upstream,
                                          self.store.run(rid)["data"].get("replans", 0) + 1, reentry=reentry)
            self.store.checkpoint(rid, key, pending)
        if pending.get("output_protocol") != "workspace-files-v1":
            raise StateConflict("Unknown design candidate protocol; preserve the original operation")
        if (pending.get("upstream_sources") != upstream
                or not pending.get("integrated") and pending.get("authority_sources") != sources):
            raise StateConflict("Design upstream authority, specification or submitted answers changed; preserve the stale candidate")
        if not pending.get("metadata"):
            outcome = await self.authoring.generate(CandidateSpec.model_validate(pending["spec"]), pending["base"],
                                                    pending["request"], **({"single_attempt": True,
                                                    "preparation": preparation} if reentry else {}))
            ref = outcome.candidate_ref
            seal = candidates.verify_seal(ref, ref.seal)
            paths = [path for path in seal.entries if path.endswith(".md") and path_allowed(path, DESIGN_SCOPES)]
            if "docs/aa2/design.md" not in paths:
                raise PolicyViolation("Architecture candidate lacks its entry document")
            metadata = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [candidates.document(ref, path).model_dump() for path in sorted(paths)]})
            pending.update(candidate=ref.model_dump(), metadata=metadata.model_dump())
            self.store.checkpoint(rid, key, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        document = DocumentMetadata.model_validate(pending["metadata"])
        data = candidates.record(ref)
        work = Path(ref.source)
        if pending.get("integrated"):
            if pending.get("delivery_design_reentry"):
                from .delivery_design_reentry import DeliveryDesignReentry
                DeliveryDesignReentry(self).require_current(rid, pending["delivery_design_reentry"])
            candidates.verify_seal(ref, ref.seal)
            if (self.store.get(rid, "design") != document.model_dump()
                    or not self.authority.accepted(rid, "design", document.model_dump())
                    or DesignDocuments(self).manifest(integration) != pending["review_documents"]):
                raise StateConflict("Accepted architecture handoff no longer matches its retained receipt")
            return document.model_dump()
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            candidates.verify_seal(ref, ref.seal)
            if reentry is not None and document.questions:
                return reentry.finish("questions")
            from .codex_project_scope import active as first_codex_project
            if first_codex_project(self.store,rid) and document.questions:
                raise PolicyViolation("First isolated Codex project cannot start architecture question re-entry")
            if document.questions:
                from .design_documents import DesignQuestions
                resolution = await self._invoke("design", {**pending["request"],
                    "design_review_evidence": DesignDocuments(self).evidence(rid, work),
                    "source_history": SourceHistory(self).collect_protected(rid, work),
                    "controller_feedback": {"previous_proposal": document.model_dump(),
                        "instruction": "Reconcile questions only using retained design decisions. Do not edit documents. "
                            "A future controller review is not a prerequisite or a user question."}},
                    DesignQuestions, work, rid, "design/question-evidence/" + ref.seal["hash"], fresh=True,
                    interactive_retry=False, workspace_access=WorkspaceAccess(mode="read_only", purpose="design_questions",
                        candidate=ref, input_seal=ref.seal))
                document = document.model_copy(update={"questions": resolution.questions})
                pending["metadata"] = document.model_dump()
                self.store.checkpoint(rid, key, pending)
                if document.questions:
                    await self._questions(rid, "design", document.questions, digest(document.model_dump()))
                    raise Replan("design", "Revise the preserved architecture candidate using the submitted product answers")
            if data["status"] == "AUTHOR_SEALED":
                candidates.precheck(ref)
            if candidates.record(ref)["status"] == "PRECHECKED":
                if reentry is not None and self.artifacts.json(candidates.record(ref)["precheck"])["protected_paths"]:
                    return reentry.finish("protection_review_required")
                await self.authoring.review_protection(ref, pending["request"])
            cached_review = pending.get("review")
            if reentry is not None and cached_review:
                raise StateConflict("Operator design re-entry already has a verdict")
            if not cached_review:
                pending.update(source_hash=tree_hash(work), review_documents=DesignDocuments(self).manifest(work),
                    review_specification=digest(self.store.get(rid, "clarify")))
                self.store.checkpoint(rid, key, pending)
                if reentry is not None:
                    return await reentry.review(ref, document, pending)
                from .document_reassessment import operation as review_operation
                operation = review_operation("design/review/" + ref.seal["hash"], pending)
                review = await self._independent_design_review(rid, ref, document, pending["request"], operation)
                pending.update(review=review.model_dump(), review_artifact=self.artifacts.put(review.model_dump(), "review"))
                if isinstance(self.agent, ProviderRouter):
                    invocation = self.store.get(rid, "invocation/" + operation) or {}
                    child = operation + "/response-retry/1"
                    if invocation.get("recovered_from") == child:
                        pending["review_correction"] = child
                    elif not review.approved and not invocation.get("completion") and not pending.get("scope_reassessment"):
                        proof = capture_design_rejection(self, rid, integration, ref, pending)
                        if proof is not None:
                            pending["native_rejection"] = proof
                self.store.checkpoint(rid, key, pending)
            review = ReviewResult.model_validate(pending["review"])
            candidates.verify_seal(ref, ref.seal)
            if not review.approved:
                reason = review.summary + "\n" + str(review.model_dump())
                if "review_correction" in pending:
                    verify_cached_design(self, rid, ref, document, pending)
                    raise RecoveryPathExhausted({"design": {"evidence": key}},
                                               corrected_rejection_reason(review.model_dump()))
                raise Replan("design", reason,
                             design_rejection=pending if "native_rejection" in pending else None, repair_review=digest(review.model_dump()))
            data = candidates.record(ref)
            retained_gate = None
            if not data.get("acceptance") and (cached_review or pending.get("review_correction")):
                retained_gate = verify_cached_design(self, rid, ref, document, pending)
            authority_updates = self.authority.acceptance(rid, "design", document.model_dump(), review)
            if not data.get("acceptance"):
                if retained_gate is None:
                    candidates.retain_gate(ref, "design_review", [pending["review_artifact"]], passed=True)
                else:
                    from .ordinary_coverage_recovery import restore_design_gate

                    restore_design_gate(candidates, ref, data, retained_gate)
                candidates.accept(ref, document.model_dump())
            commit = self.workspaces.accept_candidate(candidates, ref, candidates.record(ref)["acceptance"], "aa2: accepted architecture")
        self.workspaces.handoff_candidate(candidates, ref, integration)
        if DesignDocuments(self).manifest(integration) != pending["review_documents"]:
            raise StateConflict("Integrated architecture differs from the reviewed document set")
        stage_data = document.model_dump()
        candidates.verify_seal(ref, ref.seal)
        self.store.publish_candidate_stage(rid, "design", pending, candidates.record(ref), sources,
            {"design": stage_data, key: {**pending, "commit": commit, "integrated": True},
            "design/review-receipt": {k: pending[k] for k in (
                "source_hash", "review_documents", "review_specification", "review", "review_artifact")},
            **authority_updates})
        return stage_data

    async def _candidate_plan(self, rid, integration, context, assessment, verification_only=False, rebuilding=False):
        from . import plan_repair_progress
        from .candidate_workspace import CandidateRef, CandidateSpec, WorkspaceAccess, source_identity_scope
        from .check_production import activation_updates
        from .models import PlanMetadata
        candidates, key = self.authoring.candidates, "candidate/plan"
        from .delivery_design_reentry import current_published_plan_consumer
        published_consumer = current_published_plan_consumer(self, rid)
        pending = published_consumer if published_consumer is not None else self.store.get(rid, key, {})
        sources = self.authority.identity(rid)
        upstream = {k: v for k, v in sources.items() if k not in {"plan", "plan_revision/current"}}
        upstream["provider_research"] = digest(self.store.get(rid, "provider_research"))
        if not pending:
            if context["specification"] != self.store.get(rid, "clarify"):
                raise StateConflict("Planner context differs from the accepted specification")
            base = self.workspaces.checkpoint(integration, f"refs/aa2/{rid}/stage-input/plan", "aa2: accepted planning inputs")
            reference = UIComparison(self).reference(rid)
            if reference:
                context = {**context, "ui_reference": reference, "controller_ui_mapping": PLAN_WIRE}
            if repair := plan_repair_progress.author_context(self, rid):
                context = {**context, **repair}
            spec = CandidateSpec.for_run(self.store, run=rid, operation="plan", stage="plan", purpose="initial_plan",
                generation=self.store.run(rid)["data"].get("replans", 0) + 1, allowed_paths=["docs/aa2/plan.md"],
                sensitive_paths=self.config.load().sensitive_paths, contracts={"authority": digest(sources)})
            pending = {"output_protocol": "workspace-files-v1", "spec": spec.model_dump(), "base": base,
                "request": context, "authority_sources": sources, "upstream_sources": upstream,
                "origin_state": self.store.task_origin_state(rid)}
            self.store.checkpoint(rid, key, pending)
        if (pending.get("output_protocol") != "workspace-files-v1" or pending.get("upstream_sources") != upstream
                or not pending.get("integrated") and pending.get("authority_sources") != sources):
            raise StateConflict("Planner upstream authority or answers changed; preserve the original candidate")
        if not pending.get("metadata"):
            outcome = await self.authoring.generate(CandidateSpec.model_validate(pending["spec"]), pending["base"], pending["request"])
            ref = outcome.candidate_ref
            document = outcome.metadata.model_copy(update={"output_protocol": "workspace-files-v1",
                "document_refs": [candidates.document(ref, "docs/aa2/plan.md").model_dump()]})
            pending.update(candidate=ref.model_dump(), metadata=document.model_dump(), author_metadata=document.model_dump())
            self.store.checkpoint(rid, key, pending)
        ref = CandidateRef.model_validate(pending["candidate"])
        document = PlanMetadata.model_validate(pending["metadata"])
        from .codex_project_scope import active as first_codex_project
        if first_codex_project(self.store,rid) and (document.mode!="implementation" or len(document.tasks)!=1
                or document.tasks[0].depends_on or document.preview or document.runtime_prepare
                or document.environment_file or document.requirements_file or verification_only or rebuilding):
            raise PolicyViolation("First isolated Codex project requires one non-UI task without external dependencies")
        if published_consumer is None and ref.version == 1 and pending.get("author_metadata"):
            ref = candidates.adopt_plan_precheck(ref, pending)
            pending = {**pending, "candidate": ref.model_dump()}
        data, work = candidates.record(ref), Path(ref.source)
        candidates.verify_seal(ref, ref.seal)
        if pending.get("integrated"):
            from .candidate_workspace import AcceptanceReceipt
            try:
                accepted = AcceptanceReceipt.model_validate(self.artifacts.json(data["acceptance"]))
                accepted_metadata = self.artifacts.json(accepted.metadata)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict("Integrated planner source lost its exact acceptance metadata") from exc
            if (data["spec"]["stage"] != "plan" or data["spec"]["purpose"] not in {"initial_plan", "plan_amendment"}
                    or accepted.candidate != ref.id or accepted.seal != ref.seal or accepted.spec_hash != digest(data["spec"])
                    or accepted_metadata != document.model_dump()):
                raise StateConflict("Integrated planner metadata belongs to another accepted source")
            transition = self.artifacts.json(ref.baseline).get("contracts", {}).get("delivery_plan_reentry")
            if transition or pending.get("delivery_design_reentry"):
                from .delivery_design_reentry import DeliveryDesignReentry
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (not transition or pending.get("delivery_design_reentry") != transition
                            or self.store.checkpoint_get_db(db, rid, transition + "/plan-publication") is None):
                        raise StateConflict("Integrated design-transition plan lacks its exact completed publication")
                    DeliveryDesignReentry(self).require_current_db(db, rid, transition)
            if self.store.get(rid, "plan") != document.model_dump() or not self.authority.accepted(rid, "plan", document.model_dump()):
                raise StateConflict("Accepted plan no longer matches its retained stage receipt")
            materialize_plan(self.store, rid, integration, document)
            return document.model_dump()
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            if data["status"] == "AUTHOR_SEALED":
                candidates.precheck(ref)
            if candidates.record(ref)["status"] == "PRECHECKED":
                await self.authoring.review_protection(ref, pending["request"])
            unmet = {c.requirement_id for c in assessment.coverage if c.status != "satisfied"}
            if not verification_only and not unmet:
                unmet = {r.id for r in assessment.requirements}
            if verification_only and document.mode != "verification_only":
                raise plan_repair_progress.rejected_candidate(
                    self, rid, pending, "Satisfied coverage requires a verification-only contract without implementation tasks")
            review_context = dict(pending["request"])
            try:
                validate_plan(document, unmet, coverage_verified=verification_only)
                mapping = UIComparison(self).prepare_mapping(rid, document)
                if mapping:
                    review_context["ui_comparison_mapping"] = mapping
                review_context["unsupported_evidence_obligations"] = validate_obligations(document, review_context)
                for task in document.tasks:
                    verification_commands(task.checks, work, document.runtime_prepare)
                review_context["verification_contract"] = self._verification_contract(verification_commands(
                    [*document.final_checks, *document.runtime_probes], work, document.runtime_prepare, prepare_all=True))
            except StateConflict:
                raise
            except AA2Error as exc:
                # Invalid authored metadata returns to its existing owner before
                # origin registration or independent acceptance, as in legacy planning.
                raise plan_repair_progress.rejected_candidate(self, rid, pending, str(exc)) from exc
            if not document.runtime_probes:
                raise plan_repair_progress.rejected_candidate(
                    self, rid, pending, "Declare lightweight runtime probes without user or production data writes")
            if assessment.frontend and document.preview is None:
                raise plan_repair_progress.rejected_candidate(
                    self, rid, pending, "Frontend plan requires a runnable preview and route mapping")
            origin_state = self.store.task_origin_state(rid)
            prior = pending["origin_state"]["origins"]
            if (origin_state["budgets"] != pending["origin_state"]["budgets"]
                    or origin_state["origins"] != pending.get("registered_origins", prior)):
                raise StateConflict("Planning task origins or cumulative counters changed")
            origins = dict(prior)
            for task in document.tasks:
                if task.id in prior:
                    task.origin_id = prior[task.id]
                elif prior and task.origin_id not in set(prior.values()):
                    raise plan_repair_progress.rejected_candidate(
                        self, rid, pending, f"Replacement task {task.id} must retain an existing origin_id")
                else:
                    task.origin_id = task.origin_id or task.id
                origins[task.id] = task.origin_id
            try:
                plan_repair_progress.validate_scope(pending["request"].get(plan_repair_progress.CONTEXT), document.model_dump())
            except AA2Error as exc:
                raise plan_repair_progress.rejected_candidate(self, rid, pending, str(exc)) from exc
            pending.update(metadata=document.model_dump(), registered_origins=origins)
            self.store.checkpoints(rid, {key: pending, "task_origins": origins})
            review_context.update(task_origins=origins, task_origin_validation={
                "status": "passed", "registration": "existing" if prior else "initial", "prior_origins": prior,
                "budget_counters_unchanged": True, "scope": "Origin registration only; independent plan review remains required"},
                plan=document.model_dump(), review_kind="plan", evidence_candidate_hash=digest(document.model_dump()),
                candidate_seal=ref.seal, project=self.contexts.build(work))
            from .document_reassessment import operation as review_operation
            review = await self._invoke("review", review_context, EvidencePlanReview, work, rid,
                review_operation("plan-review", pending), fresh=True, interactive_retry=False,
                workspace_access=WorkspaceAccess(mode="read_only", purpose="plan_review", candidate=ref, input_seal=ref.seal))
            review_context = self.authority.context(rid, review, review_context)
            current_admission = admission_context(lambda name: self.store.get(rid, name),
                shared_browsers=self.config.load().shared_cache.enabled)
            if any(review_context.get(name) != value for name, value in current_admission.items()):
                raise StateConflict("Plan admission inputs changed during review")
            try:
                validate_admission_review(document, review, review_context)
            except HumanIntervention:
                self.store.checkpoint(rid, "evidence_admission/blocked", {
                    "plan": document.model_dump(), "review": review.model_dump(), "context": review_context})
                raise
            except AA2Error as exc:
                PlanReviewRecovery(self).route(rid, work, document.model_dump(), review, upstream_context=review_context)
                details = "".join(f"\n\n[{finding.severity}] {finding.location}\n{finding.description}"
                                  f"\n证据：{finding.evidence}\n修复要求：{finding.resolution}" for finding in review.findings)
                reason = str(exc) + "\n" + review.summary + details
                plan_repair_progress.record_admission_rejection(self, rid, review, reason)
                raise Replan("plan", reason, repair_review=digest(review.model_dump())) from exc
            authority_updates = self.authority.acceptance(rid, "plan", document.model_dump(), review)
            admission = admission_record(document, review, review_context)
            review_ref = self.artifacts.put(review.model_dump(), "review")
            pending.update(review=review.model_dump(), review_artifact=review_ref, admission=admission)
            self.store.checkpoints(rid, {key: pending, "evidence_admission/initial": admission})
            if not candidates.record(ref).get("acceptance"):
                candidates.retain_gate(ref, "plan_review", [review_ref, self.artifacts.put(admission, "plan_admission")], passed=True)
                candidates.accept(ref, document.model_dump())
            commit = self.workspaces.accept_candidate(candidates, ref, candidates.record(ref)["acceptance"], "aa2: accepted plan")
            self.workspaces.handoff_candidate(candidates, ref, integration)
            candidates.verify_seal(ref, ref.seal)
            updates = {"plan": document.model_dump(), key: {**pending, "commit": commit, "integrated": True},
                       **activation_updates(admission), **authority_updates}
            if mapping:
                updates[MAPPING] = mapping
            if rebuilding:
                self.authority.commit(rid, "plan", document.model_dump(), review, updates, work)
            else:
                self.store.publish_candidate_stage(rid, "plan", pending, candidates.record(ref), sources, updates)
        return document.model_dump()

    async def _candidate_environment(self, ref, rid, plan, review_context, *, coverage_commands=(), require_current=None, completion_out=None,
                                     completion_publication=None):
        """Prepare dependencies and finite source generators on the authored directory."""
        from .candidate_workspace import execution_scope
        from .environment import Environment
        from .environment_generation import ready_before_generation, reserve as reserve_outputs
        candidates = self.authoring.candidates
        inspection_owner = candidates.record(candidates.derived_ref(ref)).get("inspection_owner")
        def current():
            if require_current is not None:
                require_current()
        current()
        work = Path(ref.source)
        contract_hash = (digest(plan.model_dump()) if plan is not None else
                         self._coverage_environment_contract(coverage_commands))
        key = "candidate-environment/" + ref.id
        saved = self.store.get(rid, key)
        profile = None
        reuse_ready = False
        if saved:
            from .candidate_environment_prerequisite import replay
            replayed = await replay(self, ref)
            if replayed is not None:
                saved = replayed
            if inspection_owner and saved.get("inspection_owner") != inspection_owner:
                raise StateConflict("Candidate environment belongs to another source inspection episode")
            if (saved.get("status") == "started" and ref.run == rid and saved.get("plan_hash") == contract_hash
                    and saved.get("input_seal") == ref.seal):
                if plan is None:
                    from .candidate_frontend_recovery import completed_environment
                    recovered = completed_environment(self, ref, contract_hash)
                    if recovered is not None:
                        saved = recovered
                failure = candidates.record(ref).get("failed_installation")
                if failure:
                    from .candidate_install_failure import require_ci_failure
                    require_ci_failure(candidates, ref, failure["key"])
                    raise StateConflict("Captured npm-ci failure requires separate cache-only approval and verified runtime publication")
                if plan is not None and not inspection_owner:
                    profile = ProjectProfile.detect(work, self.config.load().project_profile)
                    reuse_ready = ready_before_generation(candidates, ref, profile, saved)
            if not reuse_ready and (saved.get("status") != "completed" or saved["plan_hash"] != contract_hash):
                raise StateConflict("Candidate environment has an unfinished or changed operation; preserve it without reinstalling")
        if saved and not reuse_ready:
            ref = candidates.derived_ref(ref)
            if saved["final_seal"] != ref.seal:
                raise StateConflict("Environment completion belongs to another candidate source generation")
            raw = saved["environment"]
            environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
            if not self.environments.valid(environment.prefix, environment.fingerprint):
                raise StateConflict("Prepared candidate environment changed; retain its installation evidence")
            if completion_publication is not None:
                completion_publication(ref, environment, saved, cached=True)
            if completion_out is not None:
                completion_out["receipt"] = saved
            return ref, environment
        if profile is None:
            profile = ProjectProfile.detect(work, self.config.load().project_profile)
        from .codex_project_scope import active as first_codex_project
        if first_codex_project(self.store,rid):
            from .environment import dependency_source_inputs
            config = self.config.load()
            conda, _, _, dependencies = dependency_source_inputs(work,config.environment,protected=config.sensitive_paths)
            if conda or dependencies.requirements or dependencies.constraints or profile.node_roots or profile.has_frontend:
                raise PolicyViolation("First isolated Codex project cannot prepare external project dependencies")
        started = {"version": 1, "status": "started", "input_seal": ref.seal, "plan_hash": contract_hash,
                   **({"inspection_owner": inspection_owner} if inspection_owner else {})}
        environment_file = plan.environment_file if plan else ""
        requirements_file = plan.requirements_file if plan else ""
        reserve_outputs(candidates, ref, profile, plan)
        if reuse_ready:
            binding = candidates.execution_binding(ref, [])
            environment = await self.environments.ready_candidate(binding, profile.name, environment_file, requirements_file)
            current()
        if not reuse_ready:
            self.store.checkpoint(rid, key, started)
        mounts = []
        for directory in profile.node_roots:
            relative = directory.relative_to(work)
            mounts.append({"path": (relative / "node_modules").as_posix(), "role": "dependency"})
            if (directory / "tsconfig.json").is_file():
                mounts.append({"path": (relative / ".next").as_posix(), "role": "output"})
        commands = ([*plan.runtime_prepare, *plan.final_checks, *(c for t in plan.tasks for c in t.checks)]
                    if plan is not None else coverage_commands)
        for command in commands:
            for output in command.outputs:
                row = {"path": output, "role": "output"}
                if row not in mounts:
                    mounts.append(row)
        candidates.prepare_runtime(ref, mounts)
        binding = candidates.execution_binding(ref, [])
        current()
        from .candidate_environment_prerequisite import begin, retain
        preparation_input = begin(self, ref, binding, started)
        if not reuse_ready:
            try:
                environment = await self.environments.ensure_candidate(binding, profile.name, environment_file, requirements_file)
            except EnvironmentCommandError as error:
                current()
                from .candidate_initial_resolution import retain as retain_initial_resolution
                retain_initial_resolution(self, preparation_input, error)
                retain(self, preparation_input, error)
                raise
        current()
        for directory in profile.node_roots:
            name = directory.relative_to(work).as_posix()
            binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            if not (directory / "package-lock.json").is_file():
                current()
                ref, _ = await self.environments.generate_candidate_lock(binding, environment, name)
                await self.authoring.review_protection(ref, review_context)
                binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            current()
            await self.environments.install_candidate_node(binding, environment, name)
            current()
            binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
            ref, receipt = await self.environments.generate_candidate_types(binding, environment, name)
            if receipt:
                await self.authoring.review_protection(ref, review_context)
            current()
        binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
        with execution_scope(binding, candidates):
            environment = await self.environments.with_resolution(work, environment)
        current()
        completion = {"version": 1, "status": "completed", "final_seal": ref.seal,
            "plan_hash": contract_hash, "environment": {"prefix": str(environment.prefix),
                "fingerprint": environment.fingerprint, "resolution": environment.resolution,
                "candidate_source": environment.candidate_source},
            **({"inspection_owner": inspection_owner} if inspection_owner else {})}
        if completion_publication is None:
            self.store.checkpoint(rid, key, completion)
        else:
            publication = completion_publication(ref, environment, completion, cached=False)
            self.store.checkpoints(rid, {key: completion}, publication=publication)
        if completion_out is not None:
            completion_out["receipt"] = completion
        return ref, environment

    def _candidate_task_request(self, rid, task, work, plan, context, state, feedback, saved):
        approval = self._task_approval_context(rid, work, context)
        design = self._task_design_context(rid, work)
        commands = self._task_commands(rid, task, work, plan)
        request = {**approval, **design, "task": task.model_dump(), "specification": context["specification"],
            "design": context.get("design"), "feedback": feedback,
            "verification_contract": self._verification_contract(commands),
            "unresolved_issues": IssueLedger(self.store, self.artifacts).unresolved(rid),
            "project": self.contexts.build(work, scopes=task.allowed_paths),
            "source_history": SourceHistory(self).collect_task(rid, work, task),
            "execution_contract": ExecutionContract(
                plan_revision=self.store.get(rid, "plan_revision/current", {}).get("revision", 1),
                task_revision=state["revision"], task_id=task.id, origin_id=task.origin_id or task.id,
                allowed_paths=task.allowed_paths, approval=approval, commands=commands).model_dump()}
        if plan.preview:
            request["preview_contracts"] = PreviewEvidence(self).contracts(rid, plan)
        from . import recording_recovery
        recording = recording_recovery.task_record(self, rid, saved, task)
        if recording:
            request["controller_recording_recovery"] = recording_recovery.context(recording)
        return request

    def _implementation_review_context(self, rid, task, saved, plan, context, implementation, ref,
                                       observation, environment, *, record_outcome=True, history_out=None):
        work = Path(ref.source)
        review_context = {**saved["request"], **self._task_approval_context(rid, work, context),
            **self._task_design_context(rid, work), "review_kind": "implementation",
            "implementation": implementation, "candidate_seal": ref.seal,
            "actual_source": self.authoring.candidates.verify_seal(ref, ref.seal).model_dump(),
            "project": self.contexts.build(work, scopes=task.allowed_paths),
            "source_history": SourceHistory(self).collect_task(rid, work, task,
                **({'producer_out': history_out} if history_out is not None else {})),
            "verification_observation": observation, "checks": saved["checks"], "source_hash": saved["source_hash"]}
        preview = PreviewEvidence(self).context(rid, work, plan, environment, task_id=task.id)
        if saved.get("preview_permit") and not preview:
            raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="evidence", step="preview_stale",
                                                   record_outcome=record_outcome))
        review_context.update(preview)
        review_context.update(UIComparison(self).first_context(rid, task, plan, ref, environment))
        return review_context

    async def _first_ui_preview(self, rid, task, plan, ref, environment, saved):
        try:
            await UIComparison(self).first_page(rid, task, plan, ref, environment)
        except PrototypeBrowserError as error:
            updated = {**saved, "phase": "rejected", "ui_comparison_error": str(error)}
            self.store.checkpoint(rid, "develop/task/" + task.id, updated)
            raise RecoveryNeeded(self._task_failure(rid, task, updated, kind="checks", step="ui_comparison",
                                                   verification_error=str(error))) from error

    async def _candidate_task(self, rid, task, base, plan, context, *, legacy_reassessment=None):
        from .candidate_workspace import (
            CandidateRef,
            CandidateSpec,
            WorkspaceAccess,
            execution_scope,
            source_identity_scope,
        )
        from .errors import CandidatePathScopeViolation
        from .models import ImplementationMetadata
        from .task_feedback import author_input, selected_feedback
        candidates = self.authoring.candidates
        key = "develop/task/" + task.id
        saved = self.store.get(rid, key, {})
        scope_refusal = saved.get("scope_refusal")
        if scope_refusal is not None and (saved.get("phase") != "rejected" or saved.get("commit")):
            raise StateConflict("Scope-rejected task source cannot be reused by inspection or acceptance")
        from .candidate_initial_terminal import reenter as reenter_initial_repair
        repaired_commit = reenter_initial_repair(self, rid, task, base, plan, context, saved)
        if repaired_commit is not None:
            return repaired_commit
        from .legacy_report_author import require_task_binding
        if require_task_binding(self, rid, saved):
            from .legacy_report_failure import finish as report_failure
            failure = report_failure(self, rid, saved)
            if failure is not None:
                raise RecoveryNeeded(failure)
            from .legacy_report_author import require_consumer
            require_consumer(self, rid, saved)
        if saved.get('generator_inspection_failure'):
            from .candidate_generator_failure import finish as finish_inspection_failure
            inspection_key = saved['generator_inspection_failure']
            previous = self.store.get(rid, inspection_key, {})
            if saved.get('recovery_permit') == previous.get('permit_key'):
                if base != previous.get('base'):
                    raise StateConflict('Failed inspection baseline changed; retain its exact source for a bound continuation')
                raise RecoveryNeeded(finish_inspection_failure(self, rid, inspection_key, task, plan, context))
        if saved.get('generator_recheck_episode') and saved.get('phase') == 'sealed':
            from .candidate_generator_handoff import rethrow
            rethrow(self, rid, saved)
        if saved.get('candidate_environment_failure'):
            from .candidate_resolution_failure import reenter
            retained_failure = reenter(self, rid, task, base, plan, saved)
            if retained_failure is not None:
                raise RecoveryNeeded(retained_failure)
        from . import candidate_initial_task
        if candidate_initial_task.eligible(saved):
            from .candidate_initial_acceptance import retain as retain_initial_acceptance
            from .candidate_initial_checks import run as formal_checks
            from .candidate_initial_commit import commit as commit_initial_repair
            from .candidate_initial_environment_runtime import acquire
            from .candidate_initial_review import observe as independent_review
            from .candidate_initial_terminal import environment_failure
            from .candidate_initial_terminal import failure as finish_initial_failure
            sealed = await candidate_initial_task.prepare(self, rid, task, base, plan, saved, context)
            owner = self.store.get(rid, sealed['initial_resolution_repair'])
            retained_failure = environment_failure(self, rid, task, owner, context)
            if retained_failure is not None:
                raise RecoveryNeeded(retained_failure)
            try:
                _, runtime = await acquire(self, rid, owner)
            except DependencyResolutionError as error:
                failed_runtime = environment_failure(self, rid, task, owner, context, error)
                if failed_runtime is None:
                    raise
                raise RecoveryNeeded(failed_runtime) from error
            checked = await formal_checks(self, rid, owner, runtime)
            if not checked['passed']:
                raise RecoveryNeeded(finish_initial_failure(self, rid, task, owner, runtime, context, checked))
            reviewed = await independent_review(self, rid, owner, runtime, context, checked)
            if not reviewed['review']['approved']:
                raise RecoveryNeeded(finish_initial_failure(self, rid, task, owner, runtime, context, checked, reviewed))
            acceptance = retain_initial_acceptance(self, rid, owner, runtime, context, checked, reviewed)
            commit = commit_initial_repair(self, rid, owner, runtime, context, checked, reviewed, acceptance)
            from .candidate_initial_terminal import success as finish_initial_repair
            return finish_initial_repair(self, rid, task, owner, runtime, context, checked, reviewed, commit)
        if saved.get('candidate_environment_failure') and saved.get('phase') in {'rejected', 'reverify'}:
            if saved['phase'] != 'rejected':
                from .candidate_generator_acceptance import accept as accept_inspection
                data = self.store.get(rid, candidates._key(saved['candidate']['id']), {})
                retained_episode = data.get('generator_recheck')
                if retained_episode and self.store.get(rid, retained_episode + '/acceptance'):
                    accept_inspection(self, rid, retained_episode, task, plan, context)
                    from .candidate_generator_commit import commit as commit_inspection
                    commit_inspection(self, rid, retained_episode, task, plan, context)
                    from .candidate_generator_success import finish as finish_inspection
                    return finish_inspection(self, rid, retained_episode, task, plan, context)
                from .candidate_generator_handoff import prepare_failure, rethrow
                from .candidate_generator_recheck import run_generator
                episode, result = await run_generator(self, rid, task, base, plan, saved)
                if result['phase'] == 'failed':
                    failed = prepare_failure(self, rid, episode)
                    rethrow(self, rid, failed)
                from .candidate_generator_protection import protect
                await protect(self, rid, episode)
                from .candidate_generator_environment import install
                try:
                    await install(self, rid, episode)
                except EnvironmentCommandError as exc:
                    raise StateConflict('Generator npm-ci failure is retained for its exact recovery handoff; do not reinstall',
                        evidence_refs=[episode + '/node-ci-observation']) from exc
                from .candidate_generator_browser import BrowserCacheMissing
                from .candidate_generator_browser import prepare as prepare_browser
                try:
                    prepare_browser(self, rid, episode)
                except BrowserCacheMissing:
                    from .candidate_browser_commands import publish_browser
                    await publish_browser(self, rid, episode)
                from .candidate_generator_completion import complete as complete_environment
                await complete_environment(self, rid, episode)
                from .candidate_generator_checks import run as generator_checks
                await generator_checks(self, rid, episode, task, plan, context)
                from .candidate_generator_review import review as generator_review
                inspection_review = await generator_review(self, rid, episode, task, plan, context)
                if not inspection_review.approved:
                    from .candidate_generator_failure import finish as finish_inspection_failure
                    raise RecoveryNeeded(finish_inspection_failure(self, rid, episode, task, plan, context))
                accept_inspection(self, rid, episode, task, plan, context)
                from .candidate_generator_commit import commit as commit_inspection
                commit_inspection(self, rid, episode, task, plan, context)
                from .candidate_generator_success import finish as finish_inspection
                return finish_inspection(self, rid, episode, task, plan, context)
            from .candidate_environment_repair import reserve_author
            saved = reserve_author(self, rid, task, base, plan, saved, context)
        if saved.get('failed_generator_repair'):
            from .candidate_environment_failure import require_owner
            reservation = self.store.get(rid, saved['failed_generator_repair'], {})
            with self.store.connect() as db:
                require_owner(self.store, db, rid, reservation['inputs']['source'])
            from .candidate_environment_repair import finish_failure
            failure = finish_failure(self, rid, task, saved)
            if failure is not None:
                raise RecoveryNeeded(failure)
            if saved.get('phase') == 'rejected':
                raise StateConflict('Reserved repair rejection needs its exact terminal handoff; another writer cannot reuse the permit')
        state_key = "task_state/" + task.id
        state = self.store.get(rid, state_key, {"version": 1, "revision": 1,
            "implementation": "pending", "evidence": "absent"})
        counter_key = "rounds/" + (task.origin_id or task.id)
        retained_reassessment = legacy_reassessment or saved.get("legacy_reassessment")
        if retained_reassessment and retained_reassessment.get("kind") == "build_prerequisite_reassessment":
            from .authoring import build_reassessment
            if build_reassessment(self, rid, task, base, plan, retained_reassessment["consumer"]) != retained_reassessment:
                raise StateConflict("Historical build reassessment changed after author reservation")
        contracts = {"task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
                     "authority": digest(self.authority.identity(rid))}
        skill_policy = self.store.get(rid, "skills/policy")
        if skill_policy is not None:
            contracts["task_skill_policy"] = skill_policy["hash"]
        if saved.get("pending_baseline") and not saved.get("commit"):
            from .task_pending_baseline import finish_failure, require_current
            failure = finish_failure(self, rid, saved)
            if failure is not None:
                raise RecoveryNeeded(failure)
            require_current(self, rid, saved)
        if saved.get("plan_successor"):
            from .plan_task_successor import require
            require(self, rid, task, base, plan, saved)
        if saved.get("plan_recheck"):
            from .plan_task_recheck import finish_failure, reconcile_environment, require
            saved = reconcile_environment(self, rid, task, base, plan, saved)
            require(self, rid, task, base, plan, saved)
            failure = finish_failure(self, rid, task, base, plan, saved)
            if failure is not None:
                raise RecoveryNeeded(failure)
        if saved.get("output_protocol") == "workspace-files-v1":
            if saved["contracts"] != contracts:
                if scope_refusal is not None:
                    raise StateConflict("Scope-rejected source cannot initialize a changed task contract")
                if saved.get("phase") == "reverify":
                    from .plan_task_recheck import prepare
                    saved = prepare(self, rid, task, base, plan, saved, contracts, context)
                else:
                    from .plan_task_successor import prepare
                    saved = prepare(self, rid, task, base, plan, saved, contracts)
            if saved.get("candidate_recheck") and not saved.get("commit"):
                from .task_rechecks import require_recheck
                require_recheck(self, rid, task, saved, base)
            elif saved.get("phase") == "reverify" and saved["base"] == base:
                from .task_rechecks import prepare_recheck
                saved = prepare_recheck(self, rid, task, saved, base)
            if saved.get("unfinished_recheck") and saved.get("phase") != "rejected" and not saved.get("commit"):
                from .task_rechecks import require_unfinished
                require_unfinished(self, rid, task, saved, base)
            if saved["base"] != base and scope_refusal is None:
                from .task_baselines import prepare_candidate_recheck, prepare_candidate_repair
                if saved.get("phase") == "sealed" and not saved.get("recovery_permit"):
                    from .task_pending_baseline import prepare
                    saved = prepare(self, rid, task, base, plan, saved, contracts, context)
                else:
                    saved = (prepare_candidate_recheck(self, rid, task, saved, base, state)
                             if saved.get("phase") == "reverify" else prepare_candidate_repair(self, rid, task, saved, base))
            if saved.get("commit"):
                if saved.get('legacy_report_author'):
                    from .legacy_report_author import require_completed
                    return require_completed(self, rid, task, plan, saved)
                if saved.get("pending_baseline"):
                    from .task_pending_baseline import require_completed
                    return require_completed(self, rid, task, saved)
                ref = CandidateRef.model_validate(saved["candidate"])
                candidates.verify_seal(ref, ref.seal)
                if saved.get("candidate_recheck"):
                    from .task_rechecks import require_completed
                    require_completed(self, rid, task, saved)
                elif saved.get("candidate_reaudit_receipt"):
                    from .task_reaudits import require_completed
                    require_completed(self, rid, task, saved)
                elif candidates.record(ref).get('generator_inspection_completed'):
                    from .candidate_generator_success import require_completed
                    require_completed(self, rid, task, saved)
                self.recovery_policy.require_task_outcome(rid, saved, task.id)
                if saved.get("plan_recheck"):
                    self._task_progress(rid, task, saved, checked=True, approved=True)
                return saved["commit"]
        if saved.get("phase") == "rejected":
            if not self.recovery_policy.task_authorized(rid, saved, task):
                raise RecoveryNeeded(self._task_failure(rid, task, saved,
                    step="candidate" if scope_refusal is not None else "checks"))
            if scope_refusal is not None:
                refused = CandidateRef.model_validate(saved["candidate"])
                rejected = candidates.record(refused)
                if (saved.get("baseline_initialization") or scope_refusal != refused.seal
                        or rejected["status"] != "AUTHOR_SEALED" or rejected.get("precheck")
                        or rejected.get("acceptance") or rejected["baseline"]["commit"] != saved["base"]
                        or saved["workspace"] != refused.source or refused.run != rid
                        or rejected["spec"]["task"] != task.id or rejected["spec"]["contracts"] != contracts):
                    raise StateConflict("Scope refusal no longer matches its exact unaccepted author source")
                try:
                    candidates.precheck_observation(refused)
                except CandidatePathScopeViolation as exc:
                    if str(exc) != saved.get("candidate_error"):
                        raise StateConflict("Sealed scope refusal changed; preserve its original evidence") from exc
                else:
                    raise StateConflict("Sealed scope refusal is missing; do not reuse the rejected source")
                if base != saved["base"]:
                    from .task_baselines import require_accepted_lineage
                    require_accepted_lineage(self, rid, saved["base"], base)
            if saved.get("baseline_initialization", {}).get("kind") == "legacy_source_initialization":
                candidates.require_initialization(CandidateSpec(run=rid, operation=key, stage="implement", purpose="task_repair",
                    task=task.id, origin=task.origin_id or task.id, allowed_paths=task.allowed_paths,
                    generation=self.store.get(rid, counter_key, {"round": 0})["round"] + 1,
                    permits=[saved["recovery_permit"]], sensitive_paths=self.config.load().sensitive_paths,
                    contracts=contracts), base, None, saved["baseline_initialization"])
            self.store.checkpoint(rid, "candidate/task-history/" + task.id + "/" + digest(saved), saved)
            # A scope refusal is history and feedback, never source ancestry.
            parent = saved.get("candidate") if scope_refusal is None else None
            saved = {"parent_candidate": parent, "previous_evidence": saved,
                     **({"plan_successor": saved["plan_successor"]} if saved.get("plan_successor") else {}),
                     **({"baseline_initialization": saved["baseline_initialization"]} if saved.get("baseline_initialization") else {}),
                     "feedback": {**selected_feedback(saved), **{k: saved[k] for k in
                         ("checks", "review", "environment_error", "candidate_error") if k in saved}},
                     "recovery_permit": saved.get("recovery_permit"), "preview_permit": saved.get("preview_permit")}
            if saved.get("baseline_initialization"):
                merged = saved["baseline_initialization"]
                if merged.get("kind") == "legacy_source_initialization":
                    saved["feedback"]["retained_legacy_source"] = {"observation": merged["observation"],
                        "initialization": merged["receipt"], "reason": "Continue from the controller-observed actual historical files. "
                        "The old JSON is retained history, not a new file-application request or passing evidence."}
                else:
                    saved["feedback"]["baseline_refresh"] = {"incoming_base": base,
                        "receipt": merged["receipt"], "conflicts": merged["conflicts"],
                        "reason": "Preserve the retained source and accepted dependency changes within the existing task scope. "
                                  "This merge is not implementation acceptance or permission to weaken validation."}
        if not saved.get("output_protocol"):
            if saved.get("phase") in {"implementing", "applied", "tested", "reverify"} and legacy_reassessment is None:
                raise StateConflict("Unversioned unfinished task needs exact legacy reconciliation before new authoring")
            if saved.get("recovery_permit"):
                permit = self.store.get(rid, saved["recovery_permit"], {})
                if permit.get("phase") != "started" or not self.recovery_policy.task_authorized(rid, saved, task):
                    raise StateConflict("New task author lacks its exact unconsumed repair permit")
            counters = self.store.get(rid, counter_key, {"round": 0, "stalled": 0, "failure": ""})
            if legacy_reassessment is None:
                counters = {**counters, "round": counters["round"] + 1}
            elif counters["round"] < 1:
                raise StateConflict("Historical prerequisite reassessment lost its already reserved task round")
            # This checkout supplies the accepted input context only. Author output
            # is never applied here, and formal checks never execute here.
            baseline_work = self.workspaces.allocate(rid, "task-input-" + task.id + "-" + base[:12], base)
            self.resources.register(baseline_work, "worktree", rid)
            if legacy_reassessment is not None:
                if tree_hash(baseline_work) != legacy_reassessment["source_hash"]:
                    raise StateConflict("Historical prerequisite reassessment has uncommitted source; preserve its original worktree")
                saved = {**saved, "legacy_reassessment": legacy_reassessment}
            feedback = selected_feedback(saved)
            request = self._candidate_task_request(rid, task, baseline_work, plan, context, state, feedback, saved)
            saved = {**saved, "output_protocol": "workspace-files-v1", "phase": "authoring", "base": base,
                "contracts": contracts, "authority_sources": self.authority.identity(rid),
                "generation": counters["round"], "request": request,
                "source_hash": tree_hash(baseline_work), "observation_id": ["implementation", task.origin_id or task.id, counters["round"]]}
            saved["author_input"] = author_input(self, rid, task, saved, feedback, capture="author_invocation")
            self.store.checkpoints(rid, {key: saved, counter_key: counters,
                state_key: {**state, "implementation": "in_progress"}})
        if not saved.get("implementation"):
            generated = []
            # Only already scoped finite generator targets may become source.
            for scope in task.allowed_paths:
                if scope.endswith(("package-lock.json", "next-env.d.ts")):
                    generated.append(scope)
            purpose = ("merge_repair" if saved.get("baseline_initialization", {}).get("conflicts") else
                       "task_repair" if (saved.get("parent_candidate") or saved.get("previous_evidence", {}).get("scope_refusal")
                                         or saved.get("baseline_initialization", {}).get("kind") in {
                           "legacy_source_initialization", "failed_generator_repair_input"})
                       else "implementation")
            spec = CandidateSpec.for_run(self.store, run=rid, operation=key, stage="implement", purpose=purpose,
                generation=saved["generation"], task=task.id, origin=task.origin_id or task.id,
                revision=str(state["revision"]), allowed_paths=task.allowed_paths, generated_paths=generated,
                sensitive_paths=self.config.load().sensitive_paths, contracts=contracts,
                permits=[saved["recovery_permit"]] if saved.get("recovery_permit") else [])
            parent = CandidateRef.model_validate(saved["parent_candidate"]) if saved.get("parent_candidate") else None
            outcome = await self.authoring.generate(spec, base, saved["request"], parent=parent,
                                                    initialization=saved.get("baseline_initialization"))
            saved.update(candidate=outcome.candidate_ref.model_dump(), workspace=outcome.candidate_ref.source,
                         implementation=outcome.metadata.model_dump(), phase="sealed")
            self.store.checkpoint(rid, key, saved)
        ref = candidates.derived_ref(CandidateRef.model_validate(saved["candidate"]))
        if saved["candidate"] != ref.model_dump():
            saved["candidate"] = ref.model_dump()
            self.store.checkpoint(rid, key, saved)
        change = ImplementationMetadata.model_validate(saved["implementation"])
        work = Path(ref.source)
        data = candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            saved["source_hash"] = tree_hash(work)
            if request_from(change):
                self.store.checkpoint(rid, key, saved)
                self._task_progress(rid, task, saved)
                raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="proposal", step="task", proposal=change.model_dump()))
            self._task_approval_context(rid, work, context)
            self._task_design_context(rid, work)
            try:
                from . import recording_recovery
                recording_binding = recording_recovery.candidate_binding(self, rid, saved, task, plan, ref)
                if data["status"] in {"AUTHOR_SEALED", "INITIALIZED"}:
                    try:
                        candidates.precheck(ref)
                    except CandidatePathScopeViolation:
                        saved["scope_refusal"] = ref.seal
                        raise
                if candidates.record(ref)["status"] == "PRECHECKED":
                    history_key = "candidate-protection-history/" + ref.id + "/" + ref.seal["hash"]
                    history = self.store.get(rid, history_key)
                    if history is None:
                        history = {"candidate": ref.model_dump(),
                                   "history": SourceHistory(self).collect_task(rid, work, task)}
                        self.store.checkpoint(rid, history_key, history)
                    if history["candidate"] != ref.model_dump() or history["history"]["source_hash"] != tree_hash(work):
                        raise StateConflict("Protection history no longer belongs to the sealed task candidate")
                    await self.authoring.review_protection(ref, {**saved["request"], "source_history": history["history"]},
                                                           recording_binding=recording_binding)
                if recording_binding is not None:
                    retained_review = candidates.record(ref).get("recording_review")
                    if saved.get("recording_review") is not None and saved["recording_review"] != retained_review:
                        raise StateConflict("Recording task review differs from its source-bound protection receipt")
                    saved["recording_review"] = retained_review
                    if not saved["recording_review"]:
                        raise StateConflict("Recording candidate lost its independent preservation review")
                    recording_recovery.require_review(saved["recording_review"], recording_binding)
                    self.store.checkpoint(rid, key, saved)
            except PolicyViolation as exc:
                if candidates.record(ref).get("recording_review"):
                    saved["recording_review"] = candidates.record(ref)["recording_review"]
                saved.update(phase="rejected", candidate_error=str(exc))
                self.store.checkpoint(rid, key, saved)
                self._task_progress(rid, task, saved)
                raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="proposal", step="candidate")) from exc
        # Accepted/committed candidates reconcile Git without reinstalling,
        # rerunning checks or obtaining another review.
        self.store.checkpoint(rid, key, saved)
        data = candidates.record(ref)
        if data.get("acceptance") and not saved.get("candidate_recheck"):
            if saved.get("phase") == "reverify":
                raise StateConflict("A new verification request cannot reuse the prior acceptance; preserve its candidate and permit")
            if self.store.get(rid, 'candidate-environment-prerequisite/' + ref.id + '/candidate-acceptance') is not None:
                from .candidate_preparation_commit import resume as resume_preparation_commit
                commit = resume_preparation_commit(self, rid, task, plan, saved, context)
                from .candidate_preparation_success import complete as complete_preparation
                return complete_preparation(self, rid, task, plan, saved, context)
            else:
                commit = self.workspaces.accept_candidate(candidates, ref, data["acceptance"], f"aa2: {task.title}")
        else:
            from .delivery_design_reentry import task_current_guard, task_inspection_scope, task_phase_record
            retained_environment = task_phase_record(self, rid, task, saved, "environment")
            try:
                if retained_environment is not None:
                    from .environment import Environment
                    raw = retained_environment["rows"]["candidate-environment/" + ref.id]["environment"]
                    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
                    if not self.environments.valid(environment.prefix, environment.fingerprint):
                        raise StateConflict("Completed task environment changed; do not reinstall")
                else:
                    environment_receipt = {}
                    guard = task_current_guard(self, rid, task, saved, base, plan)
                    with task_inspection_scope(self, rid, task, saved, base, plan):
                        ref, environment = await self._candidate_environment(ref, rid, plan, saved["request"],
                            completion_out=environment_receipt, **({"require_current": guard} if guard is not None else {}))
            except DependencyResolutionError as exc:
                from .candidate_resolution_failure import observe, retain
                saved, failure = retain(self, rid, task, plan, saved, exc)
                observe(self, rid, task, saved, failure)
                raise RecoveryNeeded(failure) from exc
            from .delivery_design_reentry import publish_task_phase
            if retained_environment is None:
                from .candidate_preparation_task import retained_tested
                prior_tested = retained_tested(self, rid, ref)
                if prior_tested is not None:
                    saved = prior_tested
                else:
                    saved.update(candidate=ref.model_dump(), phase="execution_ready")
                    if not publish_task_phase(self, rid, task, saved, "environment", environment, environment_receipt=environment_receipt["receipt"]):
                        from .candidate_preparation_task import publish_ready
                        if not publish_ready(self, rid, task, saved, environment, environment_receipt["receipt"]):
                            self.store.checkpoint(rid, key, saved)
            from .candidate_preparation_checks import run as preparation_checks
            preparation_observation = await preparation_checks(self, rid, task, plan, saved, environment)
            if preparation_observation is not None:
                from .candidate_preparation_task import publish_tested
                saved = publish_tested(self, rid, task, plan, saved, environment, preparation_observation)
                from .candidate_preparation_review import review as review_preparation
                with execution_scope(candidates.execution_binding(ref,
                        self._task_commands(rid, task, work, plan), environment=environment.execution_binding()), candidates):
                    await self._first_ui_preview(rid, task, plan, ref, environment, saved)
                preparation_review = await review_preparation(self, rid, task, plan, saved, environment, context)
                from .candidate_preparation_task import publish_reviewed
                saved = publish_reviewed(self, rid, task, plan, saved, environment, preparation_review, context)
                from .candidate_preparation_gates import retain as retain_preparation_gates
                retain_preparation_gates(self, rid, task, plan, saved, environment, context)
                from .candidate_preparation_acceptance import accept as accept_preparation
                accept_preparation(self, rid, task, plan, saved, environment, context)
                from .candidate_preparation_commit import commit as commit_preparation
                commit_preparation(self, rid, task, plan, saved, environment, context)
                from .candidate_preparation_success import complete as complete_preparation
                return complete_preparation(self, rid, task, plan, saved, context)
            commands = self._task_commands(rid, task, work, plan)
            binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
            with execution_scope(binding, candidates), task_inspection_scope(self, rid, task, saved, base, plan):
                saved["source_hash"] = tree_hash(work)
                retained_checks = task_phase_record(self, rid, task, saved, "checks")
                if retained_checks is not None:
                    checks = [CheckResult.model_validate(row) for row in retained_checks["consumer"]["checks"]]
                else:
                    checks = await self._checks(rid, commands, work, environment, task)
                    saved.update(phase="tested", checks=[c.model_dump() for c in checks])
                    if not publish_task_phase(self, rid, task, saved, "checks", environment, commands=commands, binding=binding):
                        self.store.checkpoint(rid, key, saved)
                self._replan_checks(rid, f"task/{task.origin_id or task.id}", commands, checks, work, environment,
                    **({"defer_task_states": True} if saved.get("pending_baseline") or saved.get("legacy_report_author") or saved.get("plan_recheck") else {}))
                if not passed(checks):
                    saved["phase"] = "rejected"
                    from .task_feedback import failure_input
                    failure = check_failure(commands, checks, task=task, evidence_ref=key)
                    failure = failure.model_copy(update={"evidence": {
                        **failure.evidence, **failure_input(self, rid, task, saved)}})
                    if saved.get('legacy_report_author'):
                        from .legacy_report_failure import finish as finish_report_failure
                        raise RecoveryNeeded(finish_report_failure(self, rid, self.store.get(rid, key), failure))
                    if saved.get('pending_baseline'):
                        from .task_pending_baseline import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, self.store.get(rid, key), failure))
                    if saved.get('failed_generator_repair'):
                        saved['failed_repair_failure'] = failure.model_dump()
                        self._task_progress(rid, task, saved, checked=True)
                        from .candidate_environment_repair import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, task, self.store.get(rid, key)))
                    if saved.get("plan_recheck"):
                        saved["plan_recheck_failure"] = failure.model_dump()
                        self._task_progress(rid, task, saved, checked=True)
                        from .plan_task_recheck import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, task, base, plan, self.store.get(rid, key)))
                    self._task_progress(rid, task, saved, checked=True)
                    self.store.checkpoints(rid, {key: saved, state_key: {**state, "evidence": "failed"}})
                    self.recovery_policy.task_outcome(rid, saved, task.id, {"status": "failed",
                        "kind": failure.kind, "evidence": key, "observation": digest(failure.evidence)})
                    raise RecoveryNeeded(failure)
                observation = self._require_task_evidence(rid, task, saved, commands, checks, work, environment)
                await self._first_ui_preview(rid, task, plan, ref, environment, saved)
                review_context = self._implementation_review_context(rid, task, saved, plan, context,
                    change.model_dump(), ref, observation, environment)
                review_key = key + "/candidate-review/" + digest([ref.seal, saved.get("observation_id"), saved.get("recovery_permit")])
                retained_review = task_phase_record(self, rid, task, saved, "review")
                if retained_review is not None:
                    review = ReviewResult.model_validate(retained_review["consumer"]["review"])
                else:
                    review = await self._invoke("review", review_context, ReviewResult, work, rid, review_key,
                        fresh=True, interactive_retry=False,
                        workspace_access=WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal))
                if saved.get('legacy_report_author'):
                    from .legacy_report_author import retain_review
                    retain_review(self, rid, saved, ref, review_key, review_context, review)
                saved["review"] = review.model_dump()
                if not publish_task_phase(self, rid, task, saved, "review", environment, review_key=review_key, review_context=review_context):
                    self.store.checkpoint(rid, key, saved)
                self._require_task_evidence(rid, task, saved, commands, checks, work, environment)
                self._task_approval_context(rid, work, context)
                self._task_design_context(rid, work)
                from .codex_ordinary_scope import active as ordinary_codex, ReviewRecorded
                from .codex_project_scope import active as first_codex_project
                if ordinary_codex(self.store.root) is not None or first_codex_project(self.store,rid):
                    # The normal invocation, issue, and task review are already
                    # recorded. Leave all downstream acceptance/recovery alone.
                    raise ReviewRecorded()
                if not review.approved:
                    if saved.get('legacy_report_author'):
                        failure = self._task_failure(rid, task, saved, kind='review', step='review', record_outcome=False)
                        from .legacy_report_failure import finish as finish_report_failure
                        raise RecoveryNeeded(finish_report_failure(self, rid, self.store.get(rid, key), failure))
                    saved["phase"] = "rejected"
                    if saved.get('pending_baseline'):
                        failure = self._task_failure(rid, task, saved, kind='review', step='review', record_outcome=False)
                        from .task_pending_baseline import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, self.store.get(rid, key), failure))
                    if saved.get('failed_generator_repair'):
                        failure = self._task_failure(rid, task, saved, kind='review', step='review', record_outcome=False)
                        saved['failed_repair_failure'] = failure.model_dump()
                        self._task_progress(rid, task, saved, checked=True)
                        from .candidate_environment_repair import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, task, self.store.get(rid, key)))
                    if saved.get("plan_recheck"):
                        failure = self._task_failure(rid, task, saved, kind="review", step="review", record_outcome=False)
                        saved["plan_recheck_failure"] = failure.model_dump()
                        self._task_progress(rid, task, saved, checked=True)
                        from .plan_task_recheck import finish_failure
                        raise RecoveryNeeded(finish_failure(self, rid, task, base, plan, self.store.get(rid, key)))
                    self._task_progress(rid, task, saved, checked=True)
                    ReviewEvidence(self.store).complete(rid, consumer_key(task), saved["checks"], updates={key: saved})
                    raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="review", step="review"))
                checks_ref = self.artifacts.put({"binding": binding.model_dump(), "checks": saved["checks"],
                    "observation": observation}, "candidate_formal_checks")
                review_ref = self.artifacts.put(self.store.get(rid, "invocation/" + review_key), "candidate_implementation_review")
                if saved.get("candidate_recheck"):
                    from .task_rechecks import require_recheck
                    require_recheck(self, rid, task, saved, base)
                    saved["recheck_receipt"] = self.artifacts.put({"version": 1,
                        "candidate": ref.model_dump(), "reservation": saved["candidate_recheck"],
                        "original_acceptance": data["acceptance"], "checks": checks_ref, "review": review_ref},
                        "candidate_task_recheck")
                    self.store.checkpoint(rid, key, saved)
                    acceptance = data["acceptance"]
                else:
                    if saved.get("plan_recheck"):
                        from .plan_task_recheck import require
                        require(self, rid, task, base, plan, saved)
                    if saved.get("unfinished_recheck"):
                        from .task_rechecks import require_unfinished
                        require_unfinished(self, rid, task, saved, base)
                    if saved.get("pending_baseline"):
                        from .task_pending_baseline import require_current
                        require_current(self, rid, saved)
                    if saved.get('legacy_report_author'):
                        from .legacy_report_author import require_consumer
                        require_consumer(self, rid, saved)
                    candidates.retain_gate(ref, "formal_checks", [checks_ref], passed=True)
                    candidates.retain_gate(ref, "implementation_review", [review_ref], passed=True)
                    acceptance = candidates.accept(ref, {**change.model_dump(), "output_protocol": "workspace-files-v1"})
                commit = self.workspaces.accept_candidate(candidates, ref, acceptance, f"aa2: {task.title}")
        guards, sources, origin_guard, cycle_snapshot = None, None, None, None
        if saved.get("candidate_recheck"):
            from .task_rechecks import publication_guards
            guards, sources = publication_guards(self, rid, task, saved, base)
        if saved.get("plan_recheck"):
            from .plan_task_recheck import publication_guards
            guards, sources, origin_guard = publication_guards(self, rid, task, base, plan, saved)
            cycle_key = "recovery/cycles/" + guards[saved["recovery_permit"]]["cycle_id"]
            cycle_snapshot = (cycle_key, self.store.get(rid, cycle_key))
            guards[cycle_key] = cycle_snapshot[1]
        if saved.get("unfinished_recheck"):
            from .task_rechecks import require_unfinished
            guards, sources = require_unfinished(self, rid, task, saved, base)
            cycle_key = "recovery/cycles/" + guards[saved["recovery_permit"]]["cycle_id"]
            cycle_snapshot = (cycle_key, self.store.get(rid, cycle_key))
            guards[cycle_key] = cycle_snapshot[1]
        saved.update(commit=commit, phase="accepted", candidate=ref.model_dump(), workspace=ref.source)
        if saved.get('legacy_report_author'):
            from .legacy_report_author import complete_success
            return complete_success(self, rid, task, plan, saved, state)
        updates = {key: saved, state_key: {**state, "implementation": "accepted", "evidence": "valid"}}
        updates.update(self.recovery_policy.task_outcome_updates(rid, saved, task.id,
            {"status": "verified", "commit": commit, "source_hash": saved["source_hash"], "evidence": key},
            **({"cycle_snapshot": cycle_snapshot} if cycle_snapshot is not None else {})))
        from .delivery_design_reentry import task_terminal_publication
        terminal_publication = task_terminal_publication(self, rid, task, saved)
        ReviewEvidence(self.store).complete(rid, consumer_key(task), saved.get("checks", []), updates=updates,
            guards=guards, authority_sources=sources, origin_state=origin_guard,
            **({"publication": terminal_publication} if terminal_publication is not None else {}),
            source_candidate=ref.model_dump() if any(saved.get(name) for name in
                ("candidate_recheck", "plan_recheck", "unfinished_recheck")) else None)
        self._task_progress(rid, task, saved, checked=True, approved=True)
        return commit

    async def _legacy_task(self, rid, task, base, plan, context):
        key = f"develop/task/{task.id}"
        saved = self.store.get(rid, key, {})
        saved = self.authority.retain_task(rid, task, saved)
        if saved.get("commit"):
            self.recovery_policy.require_task_outcome(rid, saved, task.id)
            return saved["commit"]
        seed = saved.get("resume_base", base)
        generation = self.store.run(rid)["data"].get("replans", 0)
        state_key = "task_state/" + task.id
        state = self.store.get(rid, state_key, {"version": 1, "revision": 1, "implementation": "pending", "evidence": "absent"})
        legacy = self.store.root / "worktrees" / rid / f"{task.id}-p{generation}"
        name = f"{task.id}-r{state['revision']}-{base[:8]}"
        work = (Path(saved["workspace"]) if saved.get("workspace") else legacy if legacy.is_dir() and not saved.get("revision")
                else self.workspaces.allocate(rid, name, seed))
        if not work.is_dir():
            raise StateConflict("Task workspace missing; restore its recovery snapshot before retrying")
        saved["workspace"] = str(work)
        self.resources.register(work, "worktree", rid)
        saved = await self.authority.reaudit_task(rid, saved, task, work)
        if saved.get("phase") == "implementing" and saved.get("patch"):
            self._task_approval_context(rid, work, context)
            if not saved.get("source_hash") and not self.workspaces.is_ancestor(base, git(work, "rev-parse", "HEAD")):
                raise PolicyViolation("Legacy partial patch lacks a source identity for dependency refresh; preserve it for reconciliation")
            if any(not path_allowed(item["path"], task.allowed_paths) for item in saved["patch"]):
                raise PolicyViolation("Prepared candidate belongs to an earlier scope; preserve it for reconciliation")
            if saved.get("source_hash") and prepared_before_hash(work, saved["patch"]) != saved["source_hash"]:
                raise PolicyViolation("Task inputs changed outside its prepared patch; preserve user edits")
            from .recording_recovery import validate_prepared as validate_recording_prepared
            validate_recording_prepared(self, rid, saved, task, plan)
            self.authority.prepared_task(rid, saved, task)
            from .output_limit_recovery import Incident
            Incident(self.store, rid).prepared(task.id, work, saved["patch"])
            apply_prepared(work, saved["patch"])
            Incident(self.store, rid).applied(task.id, work, saved["patch"])
            saved.update(phase="applied", source_hash=tree_hash(work))
            self.store.checkpoint(rid, key, saved)
        saved, work = refresh_task_baseline(self, rid, task, saved, work, base, state["revision"])
        if saved.get("legacy_inspection") and saved.get("phase") not in {"reverify", "applied", "tested"}:
            raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="integration", step="baseline_refresh"))
        # Round counters live outside invalidated plan checkpoints.
        counter_key = f"rounds/{task.origin_id or task.id}"
        counters = self.store.get(rid, counter_key, {"round": 0, "stalled": 0, "failure": ""})
        while True:
            approval_context = self._task_approval_context(rid, work, context)
            design_context = self._task_design_context(rid, work)
            self.store.checkpoint(rid, key, saved)
            commands = self._task_commands(rid, task, work, plan)
            if saved.get("phase") == "reverify":
                saved.update(phase="applied", implementation=ImplementationResult(summary="Controller re-verification of retained implementation").model_dump())
                self.store.checkpoint(rid, key, saved)
            if saved.get("phase") not in {"implementing", "applied", "tested"}:
                counters = self.store.get(rid, counter_key, counters)
                if saved.get("phase") == "rejected":
                    if saved.get("source_hash") and saved["source_hash"] != tree_hash(work):
                        raise PolicyViolation("Retained rejected candidate changed; preserve user edits before recovery")
                    from .task_authority import plan_reassessment
                    reassessment = plan_reassessment(self, rid, task, saved)
                    if reassessment is not None:
                        raise RecoveryNeeded(reassessment)
                    if not self.recovery_policy.task_authorized(rid, saved, task):
                        raise RecoveryNeeded(self._task_failure(rid, task, saved))
                counters["round"] += 1
                saved = {"phase": "implementing", "workspace": str(work), "source_hash": tree_hash(work),
                    "authority_sources": self.authority.identity(rid),
                    "preview_permit": saved.get("preview_permit"),
                    "recovery_permit": saved.get("recovery_permit"),
                    "observation_id": ["implementation", task.origin_id or task.id, counters["round"]], "feedback": {
                    **saved.get("feedback", {}), **{k: v for k, v in saved.items() if k in {
                        "checks", "review", "recording_review", "environment_error", "environment_failure", "candidate_error", "controller_recheck", "controller_approval_recheck"}}}}
                self.store.checkpoints(rid, {key: saved, counter_key: counters,
                    state_key: {**state, "implementation": "in_progress"}})
            from .task_feedback import author_input, selected_feedback
            feedback = selected_feedback(saved)
            if not saved.get("implementation"):
                source = tree_hash(work)
                if saved.get("source_hash") and saved["source_hash"] != source:
                    raise StateConflict("Author input source changed; preserve the task and user edits before continuing")
                saved["author_input"] = author_input(self, rid, task, {**saved, "source_hash": source},
                    feedback, capture="author_invocation")
            task_context = {**approval_context, **design_context, "task": task.model_dump(), "specification": context["specification"],
                            "verification_contract": self._verification_contract(commands),
                            "design": context.get("design"), "feedback": feedback, "unresolved_issues": IssueLedger(self.store, self.artifacts).unresolved(rid),
                            "project": self.contexts.build(work, scopes=task.allowed_paths)}
            from . import recording_recovery
            recording = recording_recovery.task_record(self, rid, saved, task)
            if recording:
                task_context['controller_recording_recovery'] = recording_recovery.context(recording)
            task_context["source_history"] = SourceHistory(self).collect_task(rid, work, task)
            if plan.preview:
                task_context["preview_contracts"] = PreviewEvidence(self).contracts(rid, plan)
            retained = feedback.get("baseline_refresh", {}).get("retained_candidate")
            if retained:
                task_context["context_files"] = [str(self.artifacts.root / retained["hash"][:2] / retained["hash"])]
            task_context["execution_contract"] = ExecutionContract(
                plan_revision=self.store.get(rid, "plan_revision/current", {}).get("revision", 1),
                task_revision=state["revision"], task_id=task.id, origin_id=task.origin_id or task.id,
                allowed_paths=task.allowed_paths, approval=approval_context,
                commands=commands).model_dump()
            if not saved.get("implementation"):
                saved["verification_contract_version"] = BUILD_CONTRACT_VERSION
                if approval_context:
                    saved["approval_context_version"] = APPROVAL_CONTEXT_VERSION
                self.store.checkpoint(rid, key, saved)
            if saved.get("implementation"):
                change = ImplementationResult.model_validate(saved["implementation"])
            else:
                from .output_limit_recovery import Incident
                retained = self.store.get(rid, "invocation/" + key, {}).get("result")
                if retained and "changes" in retained and "output_protocol" not in retained:
                    change = ImplementationResult.model_validate(retained)
                elif Incident(self.store, rid).active():
                    change = await self._invoke("implement", task_context, ImplementationResult, work, rid, key)
                else:
                    raise StateConflict("Legacy task has no precisely persisted author result; new calls require workspace-files-v1")
            if request_from(change):
                if saved.get("source_hash") and saved["source_hash"] != tree_hash(work):
                    raise StateConflict("Author request source changed; preserve the task and user edits before continuing")
                # An earlier sibling failure may be adjudicated first. Preserve
                # this complete proposal before aggregation or cancellation so
                # resume cannot re-author it merely because shared context changed.
                saved["implementation"] = change.model_dump()
                self.store.checkpoint(rid, key, saved)
                self._task_progress(rid, task, saved)
                raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="proposal", step="task",
                    proposal=change.model_dump()))
            self._task_approval_context(rid, work, context)
            if saved.get("phase") == "implementing":
                # Persist the candidate before applying it. Full writes are idempotent;
                # replace changes use a postimage check when recovering an interrupted apply.
                saved["implementation"] = change.model_dump()
                self.store.checkpoint(rid, key, saved)
                try:
                    prepared = saved.get("patch")
                    if prepared is None:
                        from .output_limit_recovery import Incident
                        if Incident(self.store, rid).active():
                            prepare_changes(work, change.changes, task.allowed_paths, protected=False)
                            changes = change.changes
                        else:
                            changes, _ = await self.patch_repair.prepare(rid, work, change.changes, task.allowed_paths,
                                stage="implement", context=task_context, operation=f"{key}/r{counters['round']}")
                        change = change.model_copy(update={"changes": changes})
                        saved["implementation"] = change.model_dump()
                        self.store.checkpoint(rid, key, saved)
                        if recording:
                            preliminary = prepare_changes(work, change.changes, task.allowed_paths, protected=False)
                            recording_recovery.check_changes(recording, preliminary)
                        prepared = prepare_changes(work, change.changes, task.allowed_paths)
                except ProtectedChange:
                    from .output_limit_recovery import Incident
                    if Incident(self.store, rid).active():
                        # The returned correction is already a historical proposal.
                        # Bind the first review to that same view used after restart.
                        task_context["source_history"] = SourceHistory(self).collect_task(rid, work, task)
                    review_context = {**task_context, "candidate_changes": change.model_dump(),
                        "review_kind": "test_changes", "purpose": "Authorize proposed protected test/config changes against requirements"}
                    recording_error = None
                    if recording:
                        review_context['recording_review_binding'] = recording_recovery.review_binding(
                            recording, saved['source_hash'], plan, preliminary, phase='implementation')
                        review_context['recording_review_instruction'] = (
                            'Independently inspect this exact before/after diff and all accepted upstream methods. '
                            'Approve only recording representation changes preserving every assertion, executed test, '
                            'viewport and required PNG/state/download bytes. A path alone is not semantic proof. '
                            'Do not approve an unactivated method change or override adopted design choices.')
                    result = await self._invoke("review", review_context,
                        recording_recovery.RecordingReview if recording else ReviewResult,
                        work, rid, key + "/test-change-review", fresh=True, _incident_acceptance="test_changes")
                    review = result.review if recording else result
                    if recording:
                        saved['recording_review'] = result.model_dump()
                        try:
                            recording_recovery.require_review(result.model_dump(), review_context['recording_review_binding'])
                        except PolicyViolation as exc:
                            recording_error = str(exc)
                    if not review.approved or recording_error:
                        saved = {**saved, "review": review.model_dump(), "candidate_error": recording_error or "Protected candidate rejected",
                                 "phase": "rejected", "workspace": str(work)}
                        self._task_progress(rid, task, saved)
                        self.store.checkpoint(rid, key, saved)
                        raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="proposal", step="candidate"))
                    prepared = prepare_changes(work, change.changes, task.allowed_paths, protected=False)
                    saved["protected_review"] = review.model_dump()
                    saved["protected_patch_hash"] = digest(prepared)
                except (PolicyViolation, PatchRepairExhausted) as exc:
                    saved = {**saved, "phase": "rejected", "candidate_error": str(exc), "workspace": str(work)}
                    self._task_progress(rid, task, saved)
                    self.store.checkpoint(rid, key, saved)
                    raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="proposal", step="candidate"))
                validate_stage_writes("develop", prepared, task.allowed_paths)
                saved["patch"] = prepared
                self.store.checkpoint(rid, key, saved)
                recording_recovery.validate_prepared(self, rid, saved, task, plan)
                self.authority.prepared_task(rid, saved, task)
                from .output_limit_recovery import Incident
                Incident(self.store, rid).prepared(task.id, work, prepared)
                apply_prepared(work, prepared)
                Incident(self.store, rid).applied(task.id, work, prepared)
                saved.update(phase="applied", source_hash=tree_hash(work))
                self.store.checkpoint(rid, key, saved)
                self.convergence.milestone(rid, task.origin_id or task.id, "candidate_applied",
                    {"source_hash": saved["source_hash"], "checkpoint": key})
            try:
                environment = await self._environment(work, rid, plan)
            except DependencyResolutionError as exc:
                saved.update(phase="rejected", environment_error=str(exc), source_hash=tree_hash(work))
                saved.pop("environment_failure", None)
                if exc.evidence:
                    saved["environment_failure"] = {**exc.evidence, "source_hash": saved["source_hash"]}
                self._task_progress(rid, task, saved)
                counters = self.store.get(rid, counter_key)
                # Retain the failed proposal even when replanning invalidates develop/.
                self.store.checkpoints(rid, {
                    key: saved, counter_key: counters,
                    f"candidate/environment-failures/{task.id}/p{generation}/r{counters['round']}": {
                        **saved, "workspace": str(work)},
                })
                raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="environment", step="environment")) from exc
            self.convergence.milestone(rid, task.origin_id or task.id, "environment_ready",
                {"source_hash": tree_hash(work), "environment_hash": environment.fingerprint})
            prior_checks = [CheckResult.model_validate(c) for c in saved.get("checks", [])]
            commands = self._task_commands(rid, task, work, plan)
            task_context["verification_contract"] = self._verification_contract(commands)
            reuse = reusable(commands, prior_checks, work, environment, self.artifacts)
            if (saved.get("phase") == "tested" and reuse.allowed
                    and ReviewEvidence(self.store).retain(rid, consumer_key(task), [c.model_dump() for c in prior_checks])):
                checks = prior_checks
            else:
                if any(row.checker_version != CHECKER_VERSION for row in prior_checks):
                    previous = {"checks": saved["checks"], "review": saved.get("review"),
                        "source_hash": saved.get("source_hash"), "reason": reuse.reason}
                    self.store.checkpoint(rid,
                        f"recovery/verification-history/{task.origin_id or task.id}/{digest(previous)}", previous)
                checks = await self._checks(rid, commands, work, environment, task)
                saved.update(phase="tested", checks=[c.model_dump() for c in checks], source_hash=tree_hash(work))
                self.store.checkpoint(rid, key, saved)
            if saved.get("legacy_inspection"):
                from .legacy_inspection import record_observation
                saved["legacy_inspection_observation"] = record_observation(
                    self, rid, task, saved, commands, checks, work, environment)
                self.store.checkpoint(rid, key, saved)
            self._replan_checks(rid, f"task/{task.origin_id or task.id}", commands, checks, work, environment)
            if not passed(checks):
                from .task_feedback import failure_input
                failure_record = check_failure(commands, checks, task=task, evidence_ref=key)
                failure_record = failure_record.model_copy(update={"evidence": {
                    **failure_record.evidence, **failure_input(self, rid, task, saved)}})
                self.store.checkpoint(rid, state_key, {**state, "evidence": "failed"})
                self._task_progress(rid, task, saved, checked=True)
                saved["phase"] = "rejected"
                self.store.checkpoint(rid, key, saved)
                self.recovery_policy.task_outcome(rid, saved, task.id, {"status": "failed",
                    "kind": failure_record.kind, "evidence": key, "observation": digest(failure_record.evidence)})
                raise RecoveryNeeded(failure_record)
            if passed(checks):
                task_context["verification_observation"] = self._require_task_evidence(
                    rid, task, saved, commands, checks, work, environment)
                task_context.update(self._task_approval_context(rid, work, context))
                task_context["source_history"] = SourceHistory(self).collect_task(rid, work, task)
                task_context.update(self._task_design_context(rid, work))
                preview_context = PreviewEvidence(self).context(rid, work, plan, environment, task_id=task.id)
                preview_required = bool(saved.get("preview_permit"))
                if preview_required and not preview_context:
                    raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="evidence", step="preview_stale"))
                task_context.update(preview_context)
                review = await self._invoke("review", {**task_context, "review_kind": "implementation", "implementation": change.model_dump(),
                                                       "project": self.contexts.build(work, scopes=task.allowed_paths),
                                                       "checks": [c.model_dump() for c in checks],
                                                       "source_hash": saved["source_hash"]}, ReviewResult, work, rid, key + "/review", fresh=True,
                                                       _incident_acceptance="implementation")
                saved["review"] = review.model_dump()
                if review.approved:
                    self._task_approval_context(rid, work, context)
                    self._task_design_context(rid, work)
                    self._require_task_evidence(rid, task, saved, commands, checks, work, environment)
                    if preview_required and not PreviewEvidence(self).context(rid, work, plan, environment, task_id=task.id):
                        raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="evidence", step="preview_stale"))
                    self._task_progress(rid, task, saved, checked=True, approved=True)
                    recovery_ref = f"refs/aa2/{rid}/tasks/{task.id}/r{state['revision']}/{base[:8]}"
                    commit = self.workspaces.checkpoint(work, recovery_ref, f"aa2: {task.title}")
                    updates = {key: {**saved, "commit": commit, "workspace": str(work), "recovery_ref": recovery_ref},
                               state_key: {**state, "implementation": "accepted", "evidence": "valid"}}
                    updates.update(self.recovery_policy.task_outcome_updates(rid, saved, task.id,
                        {"status": "verified", "commit": commit, "source_hash": saved["source_hash"], "evidence": key}))
                    ReviewEvidence(self.store).complete(rid, consumer_key(task), [c.model_dump() for c in checks],
                                                        updates=updates)
                    return commit
            self._task_progress(rid, task, saved, checked=True)
            saved["phase"] = "rejected"
            ReviewEvidence(self.store).complete(rid, consumer_key(task), [c.model_dump() for c in checks], updates={key: saved})
            raise RecoveryNeeded(self._task_failure(rid, task, saved, kind="review", step="review"))
    def browser_check_version(self):
        if not self.environments.shared.enabled:
            return PROTOTYPE_BROWSER_VERSION
        from .browser_cache import BrowserCache
        return f"{PROTOTYPE_BROWSER_VERSION}:" + digest(BrowserCache(self.environments).current_identity())

    async def _ensure_browser(self, rid, workspace):
        from .browser_cache import BrowserCache, local_chromium_ready

        shared = self.environments.shared.enabled
        if shared:
            record = BrowserCache(self.environments).prototype_ready()
            if record:
                browser_environment(Path(record["path"]), BrowserCache(self.environments).current_identity())
                return
        cache = self.store.root / "cache/browsers"
        if not shared:
            cache.mkdir(parents=True, exist_ok=True)
            self.resources.register(cache, "cache", rid)
        key = "infrastructure/browser/" + digest([str(workspace), tree_hash(workspace)])
        while shared or not local_chromium_ready(cache):
            previous = self.store.get(rid, key, {"attempts": 0})
            attempt = previous["attempts"] + 1
            permit = None
            if previous["attempts"]:
                if prototype_admission.selected(self.store, rid) and not self.store.get(rid, prototype_admission.PUBLICATION):
                    raise prototype_admission.Blocked("Admitted prototype browser preparation needs operator action")
                if (self.store.get(rid, "delivery/journal") or {}).get("publication_started"):
                    raise HumanIntervention(HumanRequirement(kind="external_input",
                        reason="发布后的浏览器环境准备失败。", action="检查浏览器下载连接与项目内工具链。",
                        resume_condition="浏览器可执行文件在项目缓存中就绪；发布记录和运行预算保持不变。",
                        evidence_refs=[key]), reason_code="browser_install_failed", phase="runtime")
                from .recovery import RecoveryDecision
                failure = FailureRecord.create(kind="environment", component="browser_environment", origin_id="browser_environment",
                    step="browser_install", obligations=[key], evidence_refs=[key], evidence={"installation": previous})
                active = {"attempt": attempt, "failure": failure.model_dump()}
                suggested = RecoveryDecision(failure_id=failure.id, action="recheck", budget_owner=failure.origin_id,
                    reason="浏览器环境准备失败，评估是否重试当前项目内的安装操作", evidence_refs=[key])
                _, permit = await self.recovery_policy.authorize(rid, failure, active, workspace, None, suggested,
                    operation=f"browser-install/{attempt}", force_decision=True, candidates={"recheck": suggested})
                self.recovery_policy.start(rid, permit)
            try:
                await self._install_browser(workspace, cache)
            except RetryableInfrastructureError as exc:
                from .installation_failure import failure_evidence
                result = {"attempts": attempt, "reason_code": "browser_install_failed", "error": str(exc),
                          **failure_evidence(exc)}
                self.store.checkpoint(rid, key, result)
                self.recovery_policy.complete(rid, permit, {"status": "failed", "evidence": key, "attempt": attempt})
                continue
            self.recovery_policy.complete(rid, permit, {"status": "verified", "evidence": key})
            return

    async def _install_browser(self, workspace, cache):
        run = self.store.current(unfinished=True)
        with observe_activity(self.store, run["id"] if run else None, "准备浏览器环境"), self.resources.temporary("browser-install") as scratch:
            if self.environments.shared.enabled:
                from .browser_cache import BrowserCache
                record = await BrowserCache(self.environments).prototype(workspace)
                browser_environment(Path(record["path"]), BrowserCache(self.environments).current_identity())
            else:
                await self.environments.install_browser(workspace, cache, scratch)

    def _agent_instructions(self, work, plan):
        atomic_write(work / "AGENTS.md", self._agent_instruction_text(work, plan), 0o644)

    def _agent_instruction_text(self, work, plan):
        path = work / "AGENTS.md"
        previous = path.read_bytes().decode("utf-8") if path.exists() else "# Project instructions\n"
        start, end = "<!-- aa2:begin -->", "<!-- aa2:end -->"
        if start in previous and end in previous:
            before, rest = previous.split(start, 1)
            _, after = rest.split(end, 1)
            previous = before + after
        sequence = verification_commands([*plan.final_checks, *plan.runtime_probes], work, plan.runtime_prepare, prepare_all=True)
        commands = "\n".join(f"- `{shlex.join(command.argv)}` (cwd: {command.cwd})" for command in sequence)
        block = f"\n{start}\nUse the versioned requirements in docs/requirements and architecture in docs/aa2.\nPreserve accepted behaviour and the DESIGN.md baseline. Run checks relevant to the change;\ncomplete the delivery checks below before shipping. Test expectation changes need independent review.\nUse project-local dependencies. Do not install into system Python, Conda base or global npm.\nStore real secrets only in designated secret files (such as .env or configured sensitive_paths). Source, tests, documentation, examples and generated material must reference environment or configuration variables, never real secret literals. Use unmistakable placeholders in examples. Never copy or link secrets into ordinary files, prompts, logs or diagnostics. Model material admission protects secret paths; it does not inspect ordinary file contents, hashes or inodes for secrets.\n\nDelivery checks:\n{commands}\n{end}\n"
        return previous.rstrip() + "\n" + block

    def _export_environment(self, work, environment):
        for source, name in (("aa2-pip.lock", "requirements.lock"), ("aa2-conda.lock", "conda-explicit.lock")):
            file = environment.prefix / source
            if file.exists():
                text = file.read_text().replace(str(environment.prefix / "aa2-source"), ".")
                atomic_write(work / "docs/aa2/environments" / environment.fingerprint / name, scrub_text(text), 0o644)

    def _prototype_hash(self, work):
        return digest([tree_hash(work / "design/prototypes"), (work / "DESIGN.md").read_text() if (work / "DESIGN.md").exists() else ""])

    def archive_workspaces(self, rid):
        root = self.store.root / "worktrees" / rid
        if root.exists():
            for workspace in root.iterdir():
                if workspace.is_dir() and not workspace.is_symlink():
                    self.workspaces.checkpoint(workspace, f"refs/aa2/{rid}/cancelled/{workspace.name}", "aa2: cancelled iteration checkpoint")

    def archive_workers(self, rid, generation):
        prefix = f"refs/aa2/{rid}/replans/{generation}/"
        archived = git(self.project, "for-each-ref", "--format=%(refname)", prefix).splitlines()
        root = self.store.root / "worktrees" / rid
        for workspace in root.iterdir() if root.exists() else []:
            if workspace.name == "integration" or not workspace.is_dir() or workspace.is_symlink():
                continue
            ref = f"refs/aa2/{rid}/replans/{generation}/{workspace.name}"
            self.workspaces.checkpoint(workspace, ref, "aa2: recovery snapshot before replanning")
            self.resources.retire_worktree(workspace, ref)
            if ref not in archived:
                archived.append(ref)
        return archived

    async def _finish_no_changes(self, rid, work, evidence_run):
        from .coverage_rereview import require_no_change_certification
        require_no_change_certification(self.store, rid)
        pending = self.store.get(rid, "candidate/readme", {})
        previous_review = self.store.get(rid, "invocation/no-change-review", {})
        if previous_review.get("workspace_access") and not pending:
            raise StateConflict("No-changes review lost its candidate consumer; do not enter legacy checkout recovery")
        from .contract_reentry import ACTIVE
        if self.store.get(rid, ACTIVE):
            raise StateConflict("No-changes shortcut cannot replace an unfinished contract rebuild")
        source_hash = tree_hash(work)
        source_run = evidence_run
        if source_run == "current-baseline":
            source_run = next((r["id"] for r in self.store.successful()
                               if r["data"].get("verified_source_hash") == source_hash), None)
        inherited = self.store.run(source_run)["data"] if source_run else {"external_dependencies": True}
        plan_data = self.store.get(source_run, "plan") if source_run else None
        if source_run:
            UIDesign(self.store, self.artifacts).inherit(rid, source_run, self.store.get(rid, "clarify", {}),
                prototype_context(self, rid)["prototype_requirement_source"])
            from .check_production import activation_updates, active_receipt
            inherited_production = active_receipt(lambda key: self.store.get(source_run, key))
            if inherited_production:
                # Original admission source is retained, not relabeled as current.
                self.store.checkpoints(rid, {"plan": plan_data, **activation_updates(inherited_production),
                    "evidence_admission/inherited": {"run_id": source_run, "plan_hash": digest(plan_data),
                        "source_binding": inherited_production["context"]["evidence_requirement_source"]["hash"],
                        "current_capture_hash": digest(self.store.get(rid, "capture")),
                        "current_coverage_hash": digest(self.store.get(rid, "clarify"))}})
            for key in ("plan", "design", "prototype", "prototype_approval", "provider_research", "verify/identity", "verify/checks", "verify/review"):
                value = self.store.get(source_run, key)
                if value is not None:
                    self.store.checkpoint(rid, key, value)
            adopted = self.store.get(source_run, "authority/accepted/design")
            if adopted:
                record = self.store.get(source_run, adopted["review_key"])
                if not record:
                    raise StateConflict("Reused design lost its independent adoption receipt")
                self.store.checkpoints(rid, {"authority/accepted/design": adopted, adopted["review_key"]: record})
            # Retain accepted implementations when a reused candidate later needs
            # repair. Current-run budget consumption is never copied or reset.
            if self.store.get(rid, "develop/done") is None and plan_data:
                inherited_tasks = {}
                for task in plan_data["tasks"]:
                    saved = self.store.get(source_run, "develop/task/" + task["id"], {})
                    inherited_tasks["develop/task/" + task["id"]] = {k: v for k, v in saved.items() if k in {"commit", "checks", "review", "source_hash"}}
                    inherited_tasks["task_state/" + task["id"]] = {"version": 1, "revision": 1, "implementation": "accepted", "evidence": "stale"}
                self.store.checkpoints(rid, {**inherited_tasks, "develop/done": [t["id"] for t in plan_data["tasks"]],
                    "task_origins": self.store.get(source_run, "task_origins", {})})
        plan = parse_plan(plan_data) if plan_data else None
        approval_context = {}
        if self.store.get(rid, "clarify", {}).get("frontend"):
            if not self.store.get(rid, "prototype") or not plan or not plan.preview:
                raise ApprovalBoundary("现有前端缺少原型审批或应用浏览器验收契约，不能跳过门禁交付")
            try:
                approval_context["prototype_approval"] = await self._ensure_prototype_approval(rid, work)
            except Replan as exc:
                raise ApprovalBoundary(f"复用前端审批未通过，已保留现场：{exc.reason}") from exc
        pending = self.store.get(rid, "candidate/readme", {})
        legacy = self.store.get(rid, "invocation/no-change-review")
        if pending.get("output_protocol") == "workspace-files-v1" or not legacy:
            from .candidate_reuse import CandidateReuse
            return await CandidateReuse(self).execute(rid, work, plan, approval_context, source_run, evidence_run, inherited)
        # Only an already persisted old review operation keeps its old source path.
        environment = await self._environment(work, rid, plan)
        return await self._verify_reused_source(rid, work, evidence_run, inherited, plan, approval_context, environment)

    def _reuse_commands(self, rid, work, plan):
        return self._candidate_checks(plan, work) if plan else (
            parse_intake(self.store.get(rid, "clarify")).verification or self.config.load().verification)

    async def _verify_reused_source(self, rid, work, evidence_run, inherited, plan, approval_context, environment, *,
                                    candidate_ref=None, review_operation="no-change-review", review_context=None):
        # A source-only match cannot establish current environment or evidence identity.
        candidate = None
        if candidate_ref is None:
            candidate = self.workspaces.checkpoint(work, f"refs/aa2/{rid}/candidate", "aa2: dependency lock verification")
            policy = self.workspaces.normalize_checkout(work, candidate)
            self.store.checkpoint(rid, "verify/checkout_policy", policy)
        candidate_hash = tree_hash(work)
        checks = self._reuse_commands(rid, work, plan)
        evidence = await self._checks(rid, checks, work, environment, phase="reuse")
        if not passed(evidence):
            self.store.checkpoint(rid, "verify/checks", [c.model_dump() for c in evidence])
            raise RecoveryNeeded(check_failure(checks, evidence, step="reuse_checks", evidence_ref="verify/checks"))
        self._require_candidate_evidence(rid, checks, evidence, work, environment,
                                         phase="reuse", expected_source=candidate_hash)
        visuals = []
        if approval_context:
            await self._ensure_browser(rid, work)
            try:
                with observe_activity(self.store, rid, "复用实现界面浏览器验收"):
                    visuals = await inspect_application(plan.preview, work, self.store.root / "visuals" / rid / "no-changes",
                                                        environment, self.sandbox, self.store.root)
            except PrototypeBrowserError as exc:
                visuals = self._archive_visuals(exc.results)
                self.store.checkpoint(rid, "verify/visuals", visuals)
                raise RecoveryNeeded(FailureRecord.create(kind="checks", component="browser", origin_id="final",
                    step="reuse_browser", obligations=[r for task in plan.tasks for r in task.requirement_ids],
                    evidence_refs=["verify/visuals"], evidence={"results": visuals, "error": str(exc)})) from exc
            visuals = self._archive_visuals(visuals)
            self.store.checkpoint(rid, "verify/visuals", visuals)
        verification_observation = self._require_candidate_evidence(
            rid, checks, evidence, work, environment, phase="reuse", expected_source=candidate_hash)
        history = SourceHistory(self)
        source_history = (history.collect_plan(rid, work, plan) if plan is not None
                          else history.collect_protected(rid, work))
        review = await self._invoke("verify", {**(review_context or {}), **approval_context, "project": self.contexts.build(work),
                                    "source_history": source_history,
                                    "preview_contracts": PreviewEvidence(self).contracts(rid, plan),
                                    "verification_contract": self._verification_contract(checks),
                                    "verification_observation": verification_observation,
                                    "specification": self.store.get(rid, "clarify"),
                                    "approved_prototype_visuals": self.store.get(rid, "prototype_approval", {}).get("visuals", []),
                                    "evidence": [c.model_dump() for c in evidence], "implemented_visuals": visuals},
                                    ReviewResult, work, rid, review_operation, fresh=True,
                                    **({"interactive_retry": False, "workspace_access": self._final_review_access(candidate_ref)}
                                       if candidate_ref is not None else {}))
        if not review.approved:
            ReviewEvidence(self.store).complete(rid, consumer_key(), [row.model_dump() for row in evidence],
                updates={"verify/review": review.model_dump(), "verify/checks": [row.model_dump() for row in evidence]})
            raise RecoveryNeeded(FailureRecord.create(kind="review", component="reuse_review", origin_id="final",
                step="reuse_review", phase="reuse", obligations=[digest(c.model_dump()) for c in checks],
                evidence_refs=["verify/review", "verify/checks"],
                evidence={"review": review.model_dump(), "checks": [row.model_dump() for row in evidence]}))
        self._task_approval_context(rid, work, {"specification": self.store.get(rid, "clarify", {})})
        if candidate_ref is not None:
            self.authoring.candidates.verify_seal(candidate_ref, candidate_ref.seal)
            if tree_hash(work) != candidate_hash:
                raise StateConflict("Reused candidate changed during verification")
        elif (tree_hash(work) != candidate_hash or git(work, "rev-parse", "HEAD") != candidate
                or git(work, "diff", "--name-only", "HEAD")):
            raise StateConflict("Reused candidate changed during verification")
        self._require_candidate_evidence(rid, checks, evidence, work, environment,
                                         phase="reuse", expected_source=candidate_hash)
        if candidate_ref is not None:
            return {"checks": [c.model_dump() for c in evidence], "review": review.model_dump(), "visuals": visuals,
                    "source_hash": candidate_hash, "identity": digest([candidate_hash, environment.fingerprint,
                        [c.model_dump() for c in evidence], review.model_dump()])}
        ReviewEvidence(self.store).complete(rid, consumer_key(), [c.model_dump() for c in evidence],
            updates={"verify/checks": [c.model_dump() for c in evidence], "verify/review": review.model_dump()})
        self.store.checkpoint(rid, "verify/identity", digest([tree_hash(work), environment.fingerprint,
                              [c.model_dump() for c in evidence], review.model_dump()]))
        self.store.update(rid, coverage_evidence=evidence_run, external_dependencies=inherited.get("external_dependencies", False))
        return await self.delivery.finish(rid, candidate=candidate, work=work, environment=environment, plan=plan, outcome="NO_CHANGES")

    async def _runtime_checks(self, rid, journal, environment):
        plan = parse_plan(journal["plan"]) if journal["plan"] else None
        commands = runtime_commands(plan, self.project, environment)
        attempt = journal.get("runtime_attempt_id") or identifier("runtime-probe")
        checks = []
        for index, command in enumerate(commands):
            identity = digest([journal["candidate"], environment.fingerprint, command.model_dump()])
            key = f"delivery/runtime/{index}"
            # Outputs and runtime caches may change without a source commit. Probe every handoff.
            results = await self._checks(rid, [command], self.project, environment, phase="runtime",
                                         operation=[attempt, index])
            if not passed(results):
                raise RuntimeVerificationError({"checks": [c.model_dump() for c in [*checks, *results]], "visuals": []})
            checks.extend(results)
            self.store.checkpoint(rid, key, {"identity": identity, "checks": [c.model_dump() for c in results]})
        evidence = {"checks": [c.model_dump() for c in checks]}
        failure = self._verification_problem(rid, commands, checks, self.project, environment,
                                             phase="runtime", expected_source=journal.get("runtime_source_hash", journal.get("source_hash")))
        if failure:
            raise RuntimeVerificationError(failure.evidence)
        if plan and plan.preview:
            await self._ensure_browser(rid, self.project)
            evidence["browser_version"] = self.browser_check_version()
            try:
                with observe_activity(self.store, rid, "交付界面运行检查"):
                    evidence["visuals"] = await inspect_application(plan.preview, self.project,
                        self.store.root / "visuals" / rid / "runtime", environment, self.sandbox, self.store.root)
            except PrototypeBrowserError as exc:
                evidence.update(visuals=self._archive_visuals(exc.results), error=str(exc))
                self.store.checkpoint(rid, "delivery/runtime-browser-failure", evidence)
                raise RuntimeVerificationError(evidence) from exc
        if "visuals" in evidence:
            evidence["visuals"] = self._archive_visuals(evidence["visuals"])
            if evidence["browser_version"] != self.browser_check_version():
                self.store.checkpoint(rid, "delivery/runtime-browser-stale", evidence)
                raise StateConflict("Application browser checker changed during runtime verification", phase="runtime")
        failure = self._verification_problem(rid, commands, checks, self.project, environment,
                                             phase="runtime", expected_source=journal.get("runtime_source_hash", journal.get("source_hash")))
        if failure:
            raise RuntimeVerificationError({**evidence, **failure.evidence})
        return evidence

    def _archive_visuals(self, rows):
        for row in rows:
            if row.get("screenshot"):
                path = Path(row["screenshot"])
                ref = self.artifacts.put_file(path, "screenshot")
                row["image_artifact"] = ref
                row["screenshot"] = str(self.artifacts.root / ref["hash"][:2] / ref["hash"])
            self._archive_visuals(row.get("tiles", []))
        return rows

    def _runtime_instructions(self, work):
        atomic_write(work / "README.md", self._runtime_instruction_text(work), 0o644)

    def _runtime_instruction_text(self, work):
        path = work / "README.md"
        text = path.read_bytes().decode("utf-8") if path.exists() else "# Project\n"
        start, end = "<!-- aa2:runtime:begin -->", "<!-- aa2:runtime:end -->"
        if start in text and end in text:
            before, rest = text.split(start, 1)
            text = before + rest.split(end, 1)[1]
        block = (f"\n{start}\n## aa2 已准备的运行环境\n\n交付成功后在项目根目录执行：\n\n"
                 "```bash\nsource .aa2/runtime.sh\n```\n\n随后执行本文的启动命令。依赖位于本项目内；"
                 "新克隆目录没有 `.aa2` 时，请按本文独立安装说明创建项目内环境。\n"
                 f"{end}\n")
        return text.rstrip() + "\n" + block

    async def _reintegrate_delivery(self, rid, journal):
        if journal.get("candidate_binding") or journal.get("identity_version") == 3:
            from .candidate_delivery import CandidateDelivery
            return await CandidateDelivery(self).reintegrate(rid, journal)
        work = Path(journal["work"])
        incoming = journal["incoming"]
        unfinished = self.store.get(rid, "candidate/delivery-repair", {})
        if unfinished and not unfinished.get("commit") and unfinished.get("phase") != "rejected":
            if not all(key in unfinished for key in ("feedback", "scopes", "trigger", "base_source")):
                raise StateConflict("Legacy unfinished delivery repair lacks its input identity; preserve and reconcile it before continuing")
            await self._delivery_repair(rid, work, unfinished["feedback"], unfinished["scopes"], observation=unfinished["trigger"])
        if journal.get("runtime_failure"):
            failure = digest([journal["candidate"], journal["runtime_failure"], journal.get("runtime_attempt_id")])
            if self.store.get(rid, "delivery/runtime_repaired") != failure:
                await self._delivery_repair(rid, work, {"runtime_failure": journal["runtime_failure"]},
                                            [p for p in git(work, "ls-files", "-z").split("\0") if p], observation="runtime/" + failure)
                self.store.checkpoint(rid, "delivery/runtime_repaired", failure)
        # A cancelled merge remains isolated and can be continued using its conflict index.
        if not self.workspaces.is_ancestor(incoming, git(work, "rev-parse", "HEAD")):
            unmerged = git(work, "diff", "--name-only", "--diff-filter=U").splitlines()
            if not unmerged:
                try:
                    git(work, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "merge", "--no-edit", "--no-ff", incoming)
                except AA2Error:
                    unmerged = git(work, "diff", "--name-only", "--diff-filter=U").splitlines()
                    if not unmerged:
                        raise
            if unmerged:
                await self._delivery_repair(rid, work, {"conflicts": unmerged, "incoming": incoming}, unmerged,
                                            observation="merge/" + digest([incoming, journal["candidate"]]))
        plan = parse_plan(journal["plan"]) if journal["plan"] else None
        while True:
            environment = await self._environment(work, rid, plan)
            self._export_environment(work, environment)
            candidate = self.workspaces.checkpoint(work, f"refs/aa2/{rid}/candidate", "aa2: reintegrated delivery")
            checkout_policy = self.workspaces.normalize_checkout(work, candidate)
            self.store.checkpoint(rid, "verify/checkout_policy", checkout_policy)
            before = tree_hash(work)
            checks = (self._candidate_checks(plan, work) if plan else
                      parse_intake(self.store.get(rid, "clarify")).verification)
            checks = checks or self.config.load().verification
            verification_operation_id = self.store.get(rid, "recovery/delivery-recheck-active") or [journal["candidate"], incoming, journal["reintegrations"]]
            batch_key = "verification/batches/" + self._verification_operation(rid, checks, work, environment,
                phase="reintegration", operation=verification_operation_id)
            observation = digest(["delivery-verification", rid, candidate, before, verification_operation_id])
            self.store.checkpoint(rid, "delivery/verification-observation", {
                "id": observation, "candidate": candidate, "source_hash": before})
            self.recovery.start_delivery_recheck(rid, work, completed_evidence=batch_key)
            try:
                evidence = await self._checks(rid, checks, work, environment, phase="reintegration",
                    operation=verification_operation_id)
            except RuntimeVerificationError as exc:
                self.recovery.complete_delivery_recheck(rid, exc.evidence)
                await self._delivery_repair(rid, work, exc.evidence,
                    [p for p in git(work, "ls-files", "-z").split("\0") if p], observation=observation)
                continue
            if not passed(evidence):
                self.recovery.complete_delivery_recheck(rid, {"checks": [c.model_dump() for c in evidence]})
                await self._delivery_repair(rid, work, {"checks": [c.model_dump() for c in evidence]},
                                            [p for p in git(work, "ls-files", "-z").split("\0") if p], observation=observation)
                continue
            if await self._recover_delivery_evidence(rid, checks, evidence, work, environment, before, observation):
                continue
            visuals = []
            approval_context = {}
            if plan and plan.preview:
                try:
                    approval_context["prototype_approval"] = await self._ensure_prototype_approval(rid, work)
                except Replan as exc:
                    self.recovery.complete_delivery_recheck(rid, {"prototype_feedback": exc.reason})
                    await self._delivery_repair(rid, work, {"prototype_feedback": exc.reason},
                        [p for p in git(work, "ls-files", "-z", "--", "design/prototypes", "DESIGN.md").split("\0") if p],
                        observation=observation)
                    continue
                await self._ensure_browser(rid, work)
                try:
                    with observe_activity(self.store, rid, "集成后界面浏览器验收"):
                        visuals = await inspect_application(plan.preview, work, self.store.root / "visuals" / rid / "reintegrated",
                                                            environment, self.sandbox, self.store.root)
                except PrototypeBrowserError as exc:
                    visuals = self._archive_visuals(exc.results)
                    self.store.checkpoint(rid, "verify/visuals", visuals)
                    self.recovery.complete_delivery_recheck(rid, {"visuals": visuals, "browser_error": str(exc)})
                    await self._delivery_repair(rid, work, {"visuals": visuals, "browser_error": str(exc)},
                        [p for p in git(work, "ls-files", "-z").split("\0") if p], observation=observation)
                    continue
            if await self._recover_delivery_evidence(rid, checks, evidence, work, environment, before, observation):
                continue
            history = SourceHistory(self)
            source_history = (history.collect_plan(rid, work, plan) if plan is not None
                              else history.collect_protected(rid, work))
            from .clause_migration import schedule
            scoped_observation = {}
            if schedule(self.store, rid, self.store.get(rid, "clarify") or {}, "verify"):
                scoped_observation["verification_observation"] = self._verification_observation(checks, evidence, environment)
            review = await self._invoke("verify", {**scoped_observation, **approval_context, "project": self.contexts.build(work), "specification": self.store.get(rid, "clarify"),
                "design_review": DesignDocuments(self).context(rid, work),
                "preview_contracts": PreviewEvidence(self).contracts(rid, plan),
                "source_history": source_history,
                "verification_contract": self._verification_contract(checks),
                "approved_prototype_visuals": self.store.get(rid, "prototype_approval", {}).get("visuals", []),
                "evidence": [c.model_dump() for c in evidence], "implemented_visuals": visuals, "incoming": incoming},
                ReviewResult, work, rid, f"reintegration-review/{journal['reintegrations']}", fresh=True)
            if not review.approved:
                self.recovery.complete_delivery_recheck(rid, {"review": review.model_dump()})
                ReviewEvidence(self.store).complete(rid, consumer_key(phase="reintegration"),
                    [c.model_dump() for c in evidence])
                await self._delivery_repair(rid, work, {"review": review.model_dump()},
                                            [p for p in git(work, "ls-files", "-z").split("\0") if p], observation=observation)
                continue
            if (tree_hash(work) != before or git(work, "rev-parse", "HEAD") != candidate
                    or git(work, "diff", "--name-only", "HEAD")):
                raise StateConflict("Reintegrated candidate changed during verification")
            if await self._recover_delivery_evidence(rid, checks, evidence, work, environment, before, observation):
                continue
            self._task_approval_context(rid, work, {"specification": self.store.get(rid, "clarify", {})})
            identity = digest([candidate, before, environment.fingerprint, [c.model_dump() for c in evidence], review.model_dump()])
            self.store.checkpoint(rid, "verify/identity", identity)
            ReviewEvidence(self.store).complete(rid, consumer_key(phase="reintegration"), [c.model_dump() for c in evidence],
                updates={"verify/checks": [c.model_dump() for c in evidence], "verify/review": review.model_dump()})
            visuals = self._archive_visuals(visuals)
            self.store.checkpoint(rid, "verify/visuals", visuals)
            self.recovery.complete_delivery_recheck(rid, {"checks": [c.model_dump() for c in evidence],
                                                         "review": review.model_dump(), "visuals": visuals})
            return {"candidate": candidate, "candidate_tree": git(work, "rev-parse", f"{candidate}^{{tree}}"),
                    "source_hash": before, "validation": identity,
                    "environment": {"prefix": str(environment.prefix), "fingerprint": environment.fingerprint,
                                    "resolution": environment.resolution}}

    async def _recover_delivery_evidence(self, rid, commands, checks, work, environment, source, observation):
        failure = self._verification_problem(rid, commands, checks, work, environment,
                                             phase="reintegration", expected_source=source)
        if failure is None:
            return False
        self.recovery.complete_delivery_recheck(rid, failure.evidence)
        await self._delivery_repair(rid, work, failure.evidence,
            [p for p in git(work, "ls-files", "-z").split("\0") if p], observation=observation)
        return True

    async def _delivery_repair(self, rid, work, feedback, scopes, *, observation=None):
        pending_key = "candidate/delivery-repair"
        previous = self.store.get(rid, pending_key, {})
        feedback_identity = digest([feedback, scopes])
        # This handler is a narrow reader of an already persisted JSON repair.
        # A new author, including a successor to a rejected old proposal, must
        # enter the direct candidate adapter before reserving another round.
        if (not previous or previous.get("feedback_identity") != feedback_identity
                or previous.get("phase") == "rejected" or "output_protocol" in previous
                or "candidate" in previous or previous.get("scopes") != scopes or previous.get("feedback") != feedback
                or observation is not None and previous.get("trigger") != observation
                or previous.get("identity") != digest([previous.get("trigger"), feedback_identity])):
            raise StateConflict("Historical delivery needs a direct-author continuation; original journal and budgets retained")
        if previous.get("commit"):
            if (previous.get("result_source") != tree_hash(work)
                    or git(work, "rev-parse", "HEAD") != previous["commit"]):
                raise StateConflict("Completed historical delivery repair changed; preserve its source")
            self._retain_legacy_delivery_wire(rid, previous)
            return
        retained = previous.get("proposal") or self.store.get(rid,
            f"invocation/delivery-repair/{previous.get('round')}", {}).get("result")
        if not previous.get("commit_intent"):
            if not isinstance(retained, dict) or "changes" not in retained or "output_protocol" in retained:
                raise StateConflict("Historical delivery has no exact retained JSON proposal; no new author or round was dispatched")
            ImplementationResult.model_validate(retained)
        self._retain_legacy_delivery_wire(rid, previous)
        resuming = (previous.get("feedback_identity") == feedback_identity
                    and not previous.get("commit") and previous.get("phase") != "rejected")
        if resuming and previous.get("commit_intent"):
            previous["commit"] = self.workspaces.finish_checkpoint(work, previous["commit_intent"])
            previous["result_source"] = tree_hash(work)
            self.store.checkpoint(rid, pending_key, previous)
            self.recovery.complete_delivery_action(rid, previous.get("recovery_permit"),
                {"status": "applied", "commit": previous["commit"], "source_hash": previous["result_source"]})
            return
        if resuming:
            source = prepared_before_hash(work, previous["patch"]) if previous.get("patch") else tree_hash(work)
            if source != previous.get("base_source"):
                raise StateConflict("Delivery repair candidate changed; preserving the pending patch and user changes")
        trigger = observation or (previous.get("trigger") if resuming else digest([tree_hash(work), feedback_identity]))
        identity = digest([trigger, feedback_identity])
        if await self.recovery.delivery_decision(rid, work, feedback, scopes, observation=identity) == "recheck":
            return
        while True:
            pending = self.store.get(rid, pending_key, {})
            if pending.get("phase") == "rejected" or pending.get("identity") != identity:
                raise StateConflict("Rejected historical delivery proposal requires a direct successor; retain its original outcome")
            rejection = pending.get("rejection", {})
            if pending.get("commit"):
                if (pending.get("result_source") != tree_hash(work)
                        or git(work, "rev-parse", "HEAD") != pending["commit"]):
                    raise StateConflict("Completed delivery repair changed before resumption; preserving user changes")
                return
            count = pending["round"]
            context = {"task": {"description": "Repair the isolated reintegration without weakening accepted behaviour", "allowed_paths": scopes},
                       "specification": self.store.get(rid, "clarify"), "project": self.contexts.build(work),
                       "feedback": {**feedback, "repair_feedback": rejection}}
            prototype = self.store.get(rid, "prototype", {})
            approval = (self.approvals.current(rid, work, prototype.get("browser_actions", []), self.browser_check_version())
                        if prototype else None)
            if approval:
                context["prototype_approval"] = self.approvals.context(approval, actions=prototype.get("browser_actions", []))
            context["execution_contract"] = ExecutionContract(
                plan_revision=self.store.get(rid, "plan_revision/current", {}).get("revision", 1),
                task_id="delivery", origin_id="delivery", allowed_paths=scopes,
                approval={"prototype_approval": context["prototype_approval"]} if approval else {}).model_dump()
            proposal = (ImplementationResult.model_validate(pending["proposal"]) if pending.get("proposal") else
                        await self._invoke("implement", context, ImplementationResult, work, rid, f"delivery-repair/{count}",
                                           _persisted_only=True))
            if request_from(proposal):
                self.store.checkpoint(rid, pending_key, {**pending, "proposal": proposal.model_dump()})
                action = await self.recovery.delivery_decision(rid, work, {"proposal": proposal.model_dump(), "prior_failure": feedback}, scopes)
                if action == "recheck":
                    return
                pending.update(phase="rejected", rejection={"controller_recovery": "Repair within the retained delivery scope; original proposal was not applied"})
                self.store.checkpoint(rid, pending_key, pending)
                continue
            if not proposal.changes:
                pending.update(phase="rejected", proposal=proposal.model_dump(),
                    rejection={"candidate_error": "Repair proposal contains no applicable changes"})
                self.store.checkpoint(rid, pending_key, pending)
                continue
            pending["proposal"] = proposal.model_dump()
            self.store.checkpoint(rid, pending_key, pending)
            contracts = "prototype_feedback" in feedback and all(p == "DESIGN.md" or p.startswith("design/prototypes/") for p in scopes)
            try:
                if pending.get("patch") is None:
                    changes, pending["patch"] = await self.patch_repair.prepare(rid, work, proposal.changes, scopes,
                        stage="implement", context=context, operation=f"delivery-repair/{count}", contracts=contracts,
                        artifact_owner="prototype" if contracts else "develop", persisted_only=True)
                    proposal = proposal.model_copy(update={"changes": changes})
                    pending["proposal"] = proposal.model_dump()
            except (PolicyViolation, PatchRepairExhausted) as exc:
                pending.update(phase="rejected", rejection={"candidate_error": str(exc)})
                self.store.checkpoint(rid, pending_key, pending)
                continue
            self.store.checkpoint(rid, pending_key, pending)
            review = (ReviewResult.model_validate(pending["review"]) if pending.get("review")
                      and self.authority.reusable(rid, pending["review"]) else
                      await self._invoke("review", {**context, "review_kind": "test_changes", "candidate_changes": proposal.model_dump()},
                                         ReviewResult, work, rid, f"delivery-repair-review/{count}", fresh=True))
            if not review.approved:
                pending.update(phase="rejected", rejection={"review": review.model_dump()})
                self.store.checkpoint(rid, pending_key, pending)
                continue
            pending["review"] = review.model_dump()
            self.store.checkpoint(rid, pending_key, pending)
            if pending.get("base_head", git(work, "rev-parse", "HEAD")) != git(work, "rev-parse", "HEAD"):
                raise StateConflict("Delivery repair HEAD changed before publication; preserving user commits")
            validate_stage_writes("prototype" if contracts else "develop", pending["patch"], scopes)
            apply_prepared(work, pending["patch"])
            pending["commit_intent"] = self.workspaces.checkpoint_intent(work, f"refs/aa2/{rid}/candidate")
            self.store.checkpoint(rid, pending_key, pending)
            pending["commit"] = self.workspaces.finish_checkpoint(work, pending["commit_intent"])
            pending["result_source"] = tree_hash(work)
            self.store.checkpoint(rid, pending_key, pending)
            self.recovery.complete_delivery_action(rid, pending.get("recovery_permit"),
                {"status": "applied", "commit": pending["commit"], "source_hash": pending["result_source"]})
            return

    def _retain_legacy_delivery_wire(self, rid, previous):
        """Retain original bytes before the mutable old operation advances."""
        key = "legacy-delivery-operation/" + previous["identity"]
        def wire(db, slot):
            try:
                return self.store.checkpoint_wire_bytes_db(db, rid, slot)
            except KeyError:
                return None
        archived = self.store.get(rid, key)
        if archived is not None:
            try:
                original = self.artifacts.json(archived["wires"]["consumer"])
                if (archived.get("version") != 1 or archived.get("identity") != previous["identity"]
                        or any(original.get(name) != previous.get(name) for name in (
                            "identity", "trigger", "feedback_identity", "scopes", "round", "base_source", "base_head"))):
                    raise ValueError("Historical operation archive binding changed")
                for ref in archived["wires"].values():
                    self.artifacts.bytes(ref)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise StateConflict("Historical delivery original bytes are missing or corrupt") from exc
            return
        with self.store.connect() as db:
            wires = {name: wire(db, slot) for name, slot in (
                ("consumer", "candidate/delivery-repair"),
                ("invocation", f"invocation/delivery-repair/{previous.get('round')}"))}
        value = {"version": 1, "identity": previous["identity"],
                 "wires": {name: self.artifacts.put(wire, "legacy_operation_wire")
                           for name, wire in wires.items() if wire is not None}}
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, rid, "candidate/delivery-repair") != previous
                    or any(wire(db, slot) != wires[name]
                        for name, slot in (("consumer", "candidate/delivery-repair"),
                            ("invocation", f"invocation/delivery-repair/{previous.get('round')}")))):
                raise StateConflict("Historical delivery operation changed before its archival boundary")
            if self.store.checkpoint_get_db(db, rid, key) is None:
                self.store._put(db, rid, key, value)

    def _delivery_final_evidence(self, rid, journal, *, fresh):
        from .contract_reentry import ACTIVE
        if self.store.get(rid, ACTIVE):
            raise StateConflict("Delivery cannot bypass an unfinished accepted contract rebuild")
        """Assess the current final observation without changing recovery state or authority."""
        snapshot = {key: self.store.get(rid, key) for key in
                    ("plan", "verify/identity", "verify/checks", "verify/visuals", "verify/candidate")}
        try:
            plan_data = snapshot["plan"]
            plan = parse_plan(plan_data) if plan_data else None
            journal_plan = parse_plan(journal["plan"]) if journal["plan"] else None
            checks = [CheckResult.model_validate(row) for row in snapshot["verify/checks"] or []]
            candidate_binding = journal.get("candidate_binding")
            expected_source = candidate_binding["source_hash"] if candidate_binding else journal["source_hash"]
            if (not checks or not snapshot["verify/identity"]
                    or snapshot["verify/identity"] != journal["validation"]
                    or plan != journal_plan
                    or any(row.source_hash != expected_source
                           or row.environment_hash != journal["environment"]["fingerprint"] for row in checks)):
                raise ValueError("Final observation is not bound to this candidate and plan")
            for row in checks:
                if row.test_runner:
                    if row.report_status != "valid" or not row.report:
                        raise ValueError("Required final machine report is missing")
                    self.artifacts.bytes(row.report)
                for ref in [*row.logs, *(item["artifact"] for item in row.attachments)]:
                    if not self.artifacts.released(ref):
                        self.artifacts.bytes(ref)
                if row.environment_resolution:
                    self.artifacts.bytes(row.environment_resolution)
            raw_visuals = snapshot["verify/visuals"]
            if raw_visuals is not None and not isinstance(raw_visuals, list):
                raise ValueError("Final browser observations must be a list")
            visuals = list(raw_visuals or [])
            required_visuals = bool(plan and plan.preview)
            if required_visuals and not visuals:
                raise ValueError("Required final browser observations are missing")
            while visuals:
                visual = visuals.pop()
                if not isinstance(visual, dict) or not isinstance(visual.get("tiles", []), list):
                    raise ValueError("Malformed final browser observation")
                if required_visuals or visual.get("screenshot") or "image_artifact" in visual:
                    self.artifacts.bytes(visual["image_artifact"])
                visuals.extend(visual.get("tiles", []))
            with self.artifacts.reading(snapshot, rid):
                if candidate_binding:
                    from .candidate_final import verification_source
                    with verification_source(self, rid, journal) as (work, environment):
                        if fresh:
                            commands = self._reuse_commands(rid, work, plan)
                            assessment = reusable(commands, checks, work, environment, self.artifacts)
                            if not assessment.allowed:
                                raise ValueError(assessment.reason)
                elif fresh:
                    work = Path(journal["work"])
                    saved = journal["environment"]
                    environment = Environment(Path(saved["prefix"]), saved["fingerprint"], saved.get("resolution", {}))
                    commands = self._candidate_checks(plan, work) if plan else (
                        parse_intake(self.store.get(rid, "clarify")).verification
                        or self.config.load().verification)
                    assessment = reusable(commands, checks, work, environment, self.artifacts)
                    if not assessment.allowed:
                        raise ValueError(assessment.reason)
        except (OSError, ValueError, TypeError, KeyError, AA2Error) as exc:
            raise StateConflict(f"Final delivery evidence is unavailable or no longer matches: {exc}",
                                phase="delivery", evidence_refs=tuple(snapshot)) from exc
        return snapshot

    def _research_service(self, rid=None):
        from .research_replacement import guard_network
        excluded = guard_network(self.store, rid) if rid is not None else ()
        options = {}
        resolver = self.config.load().research_resolver
        if resolver is not None:
            options["resolver_config"] = resolver
        if excluded:
            options["excluded_hosts"] = excluded
        return ResearchService(self.artifacts, **options)

    def _research_review_request(self, rid, document, retrieved, candidate):
        from . import research_gate
        from .codex_project_scope import active as first_codex_project
        from .research_review_operation import LEGACY, candidate_operation

        recovery = ResearchAcquisitionRecovery(self)
        recovery.validate_retrieved(rid, document, retrieved)
        acquisition = recovery.context(rid)
        if acquisition and candidate and retrieved:
            pending = self.store.get(rid, "candidate/provider_research") or {}
            if pending.get("spec", {}).get("contracts", {}).get(research_gate.ACQUISITION) == research_gate.ACQUISITION_VERSION:
                from .research_rereview import _capture_evidence
                _capture_evidence(self, rid, pending, lambda k: self.store.get(rid, k), {}, replacement=True)
        operation = PlanReviewRecovery(self).research_operation(rid)
        if operation == LEGACY and candidate is not None and not first_codex_project(self.store, rid):
            operation = candidate_operation(lambda key: self.store.get(rid, key), candidate,
                                            self.store.run(rid)["data"].get("replans", 0))
        from .document_reassessment import operation as review_operation
        operation = review_operation(operation, self.store.get(rid, "candidate/provider_research") or {})
        return operation, {"review_kind": "research", "research": document, "retrieved_sources": retrieved,
                           **({RESEARCH_ACQUISITION_CONTEXT: acquisition} if acquisition else {})}

    async def _review_research(self, rid, work, document, retrieved, *, candidate=None):
        from . import research_gate
        from .candidate_workspace import WorkspaceAccess

        operation, request = self._research_review_request(rid, document, retrieved, candidate)
        research_gate.reserve(self.store, rid, operation, candidate, document, retrieved)
        review = await self._invoke("review", request, ReviewResult, work, rid, operation, fresh=True,
                                    **({"interactive_retry": False, "workspace_access": WorkspaceAccess(mode="read_only",
                                        purpose="research_review", candidate=candidate, input_seal=candidate.seal)}
                                       if candidate else {}))
        if not review.approved:
            from . import research_dates
            pending = self.store.get(rid, "candidate/provider_research") or {}
            if candidate and research_dates.local_only(self.authority.receipt(rid, review.model_dump()), pending):
                raise research_dates.CitationCorrection(review.model_dump())
            ResearchAcquisitionRecovery(self).reject_review(rid, document, retrieved, review)
            raise Replan("provider_research", review.summary, repair_review=digest(review.model_dump()))
        return review

    def _candidate_checks(self, plan, work):
        # Whole-source evidence remains conservative: accepted implementation is
        # retained, but every required check is executed on the final candidate.
        checks = [c for task in plan.tasks for c in task.checks]
        commands = [*plan.final_checks, *checks, *plan.runtime_probes]
        try:
            return verification_commands(commands, work, plan.runtime_prepare, prepare_all=True)
        except VerificationPreparationError as exc:
            run = self.store.current(unfinished=True)
            if run and not self.store.get(run["id"], "delivery/journal"):
                raise self._preparation_failure(run["id"], commands, work, exc) from exc
            raise
