"""Durable recovery orchestration at a completed worker-batch boundary."""
from __future__ import annotations

from pathlib import Path

from .action_authority import STAGE_REENTRY_ACTIONS
from .builds import verification_commands
from .collection import policy_identity
from .contract_corrections import (
    contract_review_binding,
    validate_contract_references,
    validate_contract_review,
)
from .errors import AA2Error, InvalidEvidenceReference, InvalidStructuredResponse, RecoveryStopped
from .evidence import assess_observation
from .evidence_refs import controller_context_catalog
from .execution_stages import current_stage_contract, stage_contract
from .faults import (
    HumanIntervention,
    HumanRequirement,
    ResourceBoundary,
    StateConflict,
    route_failure,
)
from .models import CheckResult, ImplementationResult, parse_intake, parse_plan
from .plan_revision import (
    PlanPatch,
    apply_patch,
    descendants,
    materialize_plan,
    timing_review_binding,
    validate_timing_references,
    validate_timing_review,
)
from .recovery import (
    Diagnosis,
    FailureRecord,
    adjudicate,
    check_kind,
    check_rows,
    evidence_aliases,
    failure_summary,
    implemented_candidate,
)
from .recovery_handoff import diagnosis_handoff
from .source_history import SourceHistory
from .stage_responsibilities import (
    correction_contract,
    correction_request,
    validate_correction_request,
)
from .task_protection_diagnosis import diagnosis_source
from .util import digest
from .workspace import git, prepared_before_hash, tree_hash


class RecoveryController:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store

    def submit(self, rid, failure):
        from .candidate_resolution_failure import submit
        if submit(self.engine, rid, failure):
            return
        active = self.store.get(rid, "recovery/active")
        if active:
            if active["failure"]["id"] != failure.id:
                raise StateConflict("Another recovery is pending; preserve both candidates")
            return
        history = self.store.get(rid, "recovery/count/" + failure.id, 0)
        failure = failure.model_copy(update={"version": 2,
            "observation_id": failure.observation_id or digest([rid, failure.id, history + 1])})
        self.store.checkpoints(rid, {
            "recovery/active": {"version": 2, "failure": failure.model_dump(), "attempt": history + 1},
            f"recovery/failures/{failure.id}/{history + 1}": failure.model_dump(),
            "recovery/count/" + failure.id: history + 1,
        })
        self.store.event(rid, "recovery.requested", {"failure": failure.id, "owner": failure.origin_id,
            "component": failure.component, "kind": failure.kind, "observation": failure.observation_id})
        self.store.record_fault(rid, {"failure": failure.id, "observation": failure.observation_id,
                                     **route_failure(failure).model_dump()})

    async def _capture_retry(self, rid, checks, work):
        failed = [row for row in checks if "evidence_collection_failed" in row.get("failure_reasons", [])]
        if not failed:
            return False
        identity = digest(failed)
        key = "evidence/capture-wait/" + identity
        requirement = HumanRequirement(kind="resource_limit", reason="测试附件未能完整归档，验收暂未通过。",
            action="调整 attachment_capture 上限或测试录制配置；候选代码、JUnit 和原始附件已保留。",
            resume_condition="采集配置或录制输入已变化；相同配置不会重复执行测试，也不会自动修改业务代码。")
        self.store.record_fault(rid, {"route": "human", "reason_code": "evidence_collection_failed", "phase": "verification",
                                     "human_requirement": requirement.model_dump()})
        if (all(row.get("capture_policy_hash") == policy_identity(self.store.root) for row in failed)
                and all(row.get("source_hash") == tree_hash(work) for row in failed)):
            old = self.store.decision_questions(rid, [f"evidence-capture/{identity}/{self.store.get(rid, key, 0)}"])
            raise RecoveryStopped(requirement.reason + requirement.action, reason_code="evidence_collection_failed",
                                  retire=[q["id"] for q in old])
        return True

    async def delivery_decision(self, rid, work, feedback, scopes, *, observation=None):
        while True:
            action = await self._delivery_decision(rid, work, feedback, scopes, observation=observation)
            if action is not None:
                return action

    async def _delivery_decision(self, rid, work, feedback, scopes, *, observation=None):
        """Same fact policy, with delivery journal authority and its existing scope/budget."""
        capture_rows = check_rows(feedback)
        capture_retry = await self._capture_retry(rid, capture_rows, work)
        observation = digest([observation or tree_hash(work), feedback])
        key = "recovery/delivery/" + observation
        saved = self.store.get(rid, key)
        published = bool((self.store.get(rid, "delivery/journal", {}) or {}).get("publication_started"))
        policy, permit = self.engine.recovery_policy, None
        if saved and saved.get("decision", {}).get("action") == "repair":
            # The caller validates a partially applied repair against its saved
            # patch preimage. An already dispatched repair may legitimately edit.
            if saved.get("permit"):
                policy.validate_consumption(rid, saved["permit"], expected={"repair"})
            elif self.store.get(rid, "authority/protocol"):
                policy.engine.authority.require_failure(rid, FailureRecord.model_validate(saved["failure"]), "repair")
            return saved["decision"]["action"]
        evidence_source = tree_hash(work)
        if saved and saved.get("evidence_source_hash", evidence_source) != evidence_source:
            raise StateConflict("Delivery recovery evidence source changed; preserve the candidate")
        if saved and saved.get("decision", {}).get("action") == "recheck" and saved.get("recheck_key"):
            reservation = self.store.get(rid, saved["recheck_key"], {})
            if reservation.get("phase") == "reserved" and reservation.get("observation") == observation:
                return "recheck"
            if reservation.get("phase") == "started":
                raise StateConflict("Interrupted delivery recheck lacks a completed observation; preserve its occupied reservation")
        evidence_ref = "recovery/delivery-evidence/" + observation
        self.store.checkpoint(rid, evidence_ref, feedback)
        kind = "integration" if feedback.get("conflicts") else "review"
        if capture_rows:
            kind = check_kind(capture_rows, default=kind)
        runtime_feedback = feedback.get("runtime_failure")
        runtime_feedback = runtime_feedback if isinstance(runtime_feedback, dict) else {}
        verification = feedback.get("verification_assessment", runtime_feedback.get("verification_assessment", {}))
        if verification.get("allowed") is False:
            kind = "evidence"
        checks = capture_rows
        recheck_identity = digest([tree_hash(work), sorted(scopes),
            [{k: row.get(k) for k in ("argv", "cwd", "command_hash", "environment_hash", "input_hash",
                                      "runtime_config_hash", "checker_version", "capture_policy_hash")} for row in checks],
            policy_identity(self.store.root)])
        recheck_key = "recovery/delivery-rechecks/" + recheck_identity
        already_rechecked = bool(self.store.get(rid, recheck_key))
        scope_refusal = None
        if feedback.get("candidate_scope_refusal"):
            from .candidate_delivery_refusal import decision_basis
            scope_refusal = decision_basis(self.engine, rid, work, feedback, scopes)
            kind = scope_refusal["kind"]
        failure = FailureRecord.create(kind=kind, component="delivery", origin_id="delivery",
            step=scope_refusal["step"] if scope_refusal else "delivery",
            phase="runtime" if published else "reintegration", observation_id=observation,
            obligations=sorted(scopes), evidence_refs=[evidence_ref], evidence={**feedback, "allowed_paths": scopes})
        count_key = "recovery/budgets/diagnosis/delivery"
        count = self.store.get(rid, count_key, self.store.get(rid, "recovery/diagnosis/" + failure.id, {"round": 0}))
        decision = adjudicate(failure, attempts=max(count["round"], int(bool(saved)), int(already_rechecked)))
        if capture_retry:
            decision = decision.model_copy(update={"action": "recheck", "reason": "Attachment capture configuration changed"})
        if feedback.get("conflicts"):
            decision = decision.model_copy(update={"action": "repair", "reason": "Repair recorded merge conflicts within controller scope"})
        active = None
        if not published:
            active_key = "recovery/delivery-policy/" + observation
            active = self.store.get(rid, active_key)
            previous_recheck = self.store.get(rid, (saved or {}).get("recheck_key", ""), {})
            if active is None or previous_recheck.get("phase") == "completed":
                number = self.store.get(rid, "recovery/delivery-policy-count", 0) + 1
                active = {"attempt": number, "failure": failure.model_dump()}
                self.store.checkpoints(rid, {active_key: active, "recovery/delivery-policy-count": number})
            active.update(diagnosis_feedback=(saved or {}).get("diagnosis_feedback"))
            if (saved or {}).get("selection"):
                from .recovery import RecoveryDecision
                decision = RecoveryDecision.model_validate(saved.pop("selection"))
                permit = saved.pop("selection_permit")
            elif not (saved or {}).get("round"):
                options = self._delivery_candidates(failure, decision)
                decision, permit = await policy.authorize(rid, failure, active, work, None, decision,
                    operation=f"delivery-choose/{count['round']}/{(saved or {}).get('diagnosis_errors', 0)}",
                    candidates=options, correction=(saved or {}).get("diagnosis_errors", 0) == 1,
                    prerequisite_resolved=capture_retry,
                    force_decision=(saved or {}).get("diagnosis_errors", 0) >= 2
                        or decision.action == "recheck" and already_rechecked)
            else:
                permit = saved.get("diagnosis_permit")
            policy.start(rid, permit)
        if decision.action == "diagnose":
            authorization_failure = failure
            project = self.engine.contexts.build(work)
            failure = failure.model_copy(update={"evidence_refs": evidence_aliases(failure, project)})
            saved = {**(saved or {}), "failure": failure.model_dump(), "evidence_source_hash": evidence_source}
            self.store.checkpoint(rid, key, saved)
            if not saved or not saved.get("round"):
                if published and (count["round"] >= self.engine.config.load().execution.max_diagnosis_rounds or saved.get("diagnosis_errors", 0) >= 2):
                    await self._grant(rid, count_key + f"/grant/{count['round']}",
                        "交付故障已达到诊断额度或诊断修正仍不合格。继续只增加一次独立诊断机会。\n" + self._summary(failure, saved))
                if tree_hash(work) != evidence_source:
                    raise StateConflict("Delivery recovery evidence source changed during diagnosis approval; preserve the candidate")
                count["round"] += 1
                saved = {**(saved or {}), "failure": failure.model_dump(), "round": count["round"],
                         "diagnosis_permit": permit}
                self.store.checkpoints(rid, {key: saved, count_key: count,
                    "recovery/diagnosis/" + failure.id: {"round": count["round"]}})
            diagnosis_context = {"review_kind": "recovery_diagnosis", "controller_stage_contract": stage_contract(),
                **self._approval(rid, work),
                "failure": failure.model_dump(), "project": project,
                "source_history": SourceHistory(self.engine).collect(rid, work, scopes),
                "diagnosis_feedback": saved.get("diagnosis_feedback"),
                "specification": self.store.get(rid, "clarify"), "delivery_journal": self.store.get(rid, "delivery/journal"),
                "constraint": "Delivery may only repair within supplied allowed_paths or recheck. Gate/plan changes require user reconciliation; never invalidate a published journal.",
                "allowed_actions": policy.proposal_actions(
                    self._delivery_candidates(failure, adjudicate(failure), diagnosed=True))}
            progress_operation = f"recovery/diagnose/{failure.id}/{saved['round']}"
            diagnosis_context.update(diagnosis_handoff(self.engine, rid, failure, permit, progress_operation, evidence_source))
            progress_basis = (policy.progress.diagnosis_basis(rid, failure, work, None, progress_operation)
                              if not published else None)
            diagnosis = policy.completed_diagnosis(rid, permit, failure, active, work, None,
                authorization_failure=authorization_failure, allow_invalid=True)
            completed_diagnosis = diagnosis is not None
            completed_rejection = self._completed_rejection(rid, permit, progress_operation, f"recovery/diagnosis-rejections/{failure.id}/{saved['round']}")
            schema_error = completed_rejection["validation_error"] if completed_rejection else None
            if diagnosis is None and completed_rejection is None:
                diagnosis, schema_error = await self._diagnose(diagnosis_context,
                    work, rid, f"recovery/diagnose/{failure.id}/{saved['round']}")
            if tree_hash(work) != evidence_source:
                raise StateConflict("Delivery recovery evidence source changed during diagnosis; preserve the candidate")
            try:
                if schema_error:
                    raise AA2Error(schema_error)
                decision = adjudicate(failure, diagnosis=diagnosis, evidence_context=diagnosis_context)
            except AA2Error as exc:
                rejection = completed_rejection or {"diagnosis": diagnosis.model_dump() if diagnosis else None, "validation_error": str(exc)}
                rejection_ref = f"recovery/diagnosis-rejections/{failure.id}/{saved['round']}"
                self._reject_diagnosis(rid, permit, rejection, updates={
                    key: {"failure": failure.model_dump(), "evidence_source_hash": evidence_source,
                          "diagnosis_feedback": rejection, "diagnosis_errors": saved.get("diagnosis_errors", 0) + 1},
                    rejection_ref: rejection}, owner=failure.origin_id, basis=progress_basis,
                    operation=progress_operation, evidence_ref=rejection_ref)
                return None
            outcome = {"status": "validated", "diagnosis": diagnosis.model_dump()}
            if not published:
                policy.progress.enroll_diagnosis(rid, failure.origin_id, progress_basis, progress_operation,
                    outcome, completed=completed_diagnosis)
            policy.complete(rid, permit, outcome)
            if not published:
                policy.progress.complete_diagnosis(rid, failure.origin_id, progress_basis, progress_operation, outcome)
                decision, assess = self._diagnosis_assessment(failure, decision)
                options = self._delivery_candidates(failure, decision, diagnosed=True)
                decision, permit = await policy.authorize(rid, failure, active, work, None, decision,
                    operation=f"delivery-dispatch/{saved['round']}", candidates=options, established=True,
                    diagnosis_assessment=assess, prerequisite_resolved=capture_retry,
                    force_decision=decision.action == "recheck" and already_rechecked)
                if decision.action == "diagnose":
                    saved.pop("round")
                    saved.update(selection=decision.model_dump(), selection_permit=permit)
                    self.store.checkpoint(rid, key, saved)
                    return None
        if decision.action not in {"repair", "recheck"}:
            self.store.checkpoint(rid, key, {"failure": failure.model_dump(), "evidence_source_hash": evidence_source, "blocked_decision": decision.model_dump()})
            raise StateConflict("交付恢复需要核对已保留的发布记录：" + decision.reason, phase="delivery")
        if tree_hash(work) != evidence_source:
            raise StateConflict("Delivery recovery evidence source changed before dispatch; preserve the candidate")
        journal = self.store.get(rid, "delivery/journal", {}) or {}
        if published and journal.get("identity_version") == 3 and decision.action in {"repair", "recheck"} and permit is None:
            # Version 3 keeps the existing selected action and budgets, but its
            # direct writer must carry the normal source-bound authorization.
            active_key = "recovery/published-delivery-policy/" + observation
            active = self.store.get(rid, active_key)
            if active is None:
                attempt = scope_refusal["attempt"] if scope_refusal else journal.get("runtime_budget_used")
                if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
                    raise StateConflict("Published repair lost its consumed runtime attempt")
                active = {"attempt": attempt, "failure": failure.model_dump()}
                self.store.checkpoint(rid, active_key, active)
            diagnosed = bool(saved and saved.get("round"))
            assessment = self._diagnosis_assessment(failure, decision)[1] if diagnosed else None
            selected_action = decision.action
            decision, permit = await policy.authorize(rid, failure, active, work, None, decision,
                operation="published-delivery-" + selected_action, candidates={selected_action: decision},
                established=diagnosed, diagnosis_assessment=assessment)
            if decision.action != selected_action:
                raise StateConflict("Published recovery did not authorize the requested scoped action")
        updates = {key: {"failure": failure.model_dump(), "decision": decision.model_dump(),
                         "evidence_source_hash": evidence_source, "permit": permit}}
        if decision.action == "recheck":
            if already_rechecked and published:
                self.store.checkpoint(rid, key, {"failure": failure.model_dump(), "evidence_source_hash": evidence_source, "blocked_decision": decision.model_dump()})
                raise ResourceBoundary("同一交付输入已自动复验一次；保留证据并等待新的修复或输入",
                    action="核对发布日志并处理已记录的故障或检查输入。",
                    condition="控制器核验新的修复或输入；相同输入不重复消费发布后复验。", phase="runtime")
            if already_rechecked:
                recheck_key += "/" + digest(permit)
            updates[recheck_key] = {"observation": observation, "failure": failure.id, "phase": "reserved",
                                    "workspace": str(work), "source_hash": evidence_source, "permit": permit}
            updates[key]["recheck_key"] = recheck_key
            updates["recovery/delivery-recheck-active"] = recheck_key
        else:
            updates["recovery/delivery-action"] = permit
        self.store.checkpoints(rid, updates)
        policy.start(rid, permit)
        self.store.event(rid, "recovery.decided", decision.model_dump())
        return decision.action

    @staticmethod
    def _delivery_candidates(failure, suggested, *, diagnosed=False):
        from .recovery import RecoveryDecision
        if suggested.action not in {"diagnose", "repair", "recheck"}:
            return {suggested.action: suggested}
        choices = {suggested.action: suggested}
        for action in (("repair", "recheck") if diagnosed else ("diagnose", "repair", "recheck")):
            choices.setdefault(action, RecoveryDecision(failure_id=failure.id, action=action,
                budget_owner="delivery", evidence_refs=failure.evidence_refs,
                reason="在控制器提供的交付候选路径范围内处理当前故障"))
        return choices

    def complete_delivery_action(self, rid, permit, outcome):
        self.engine.recovery_policy.complete(rid, permit, outcome)
        record = self.store.get(rid, permit) if permit else None
        if record:
            key = "recovery/cycles/" + record["cycle_id"]
            cycle = self.store.get(rid, key)
            self.store.checkpoint(rid, key, {**cycle, "phase": "completed", "outcomes": outcome})

    def start_delivery_recheck(self, rid, work, *, completed_evidence=None):
        key = self.store.get(rid, "recovery/delivery-recheck-active")
        if not key:
            return
        saved = self.store.get(rid, key, {})
        if saved.get("phase") != "reserved":
            observation = self.store.get(rid, completed_evidence, {}) if completed_evidence else {}
            if (saved.get("phase") != "started" or observation.get("phase") != "completed"
                    or observation.get("source_hash") != tree_hash(work)):
                raise StateConflict("Interrupted delivery recheck has no durable completion; reservation remains occupied")
        if saved.get("workspace") != str(work) or saved.get("source_hash") != tree_hash(work):
            raise StateConflict("Reserved delivery recheck input changed; preserve recovery evidence")
        self.engine.recovery_policy.validate_consumption(rid, saved.get("permit"), expected={"recheck"})
        self.store.checkpoint(rid, key, {**saved, "phase": "started"})

    def complete_delivery_recheck(self, rid, outcome):
        key = self.store.get(rid, "recovery/delivery-recheck-active")
        if not key:
            return
        saved = self.store.get(rid, key, {})
        if saved.get("phase") == "started":
            self.store.checkpoints(rid, {key: {**saved, "phase": "completed", "outcome": outcome},
                                        "recovery/delivery-recheck-active": None})
            self.complete_delivery_action(rid, saved.get("permit"), {"status": "observed", "outcome": outcome})

    def _approval(self, rid, work):
        prototype = self.store.get(rid, "prototype", {})
        approval = self.engine.approvals.current(rid, work, prototype.get("browser_actions", []), self.engine.browser_check_version()) if prototype else None
        return {"prototype_approval": self.engine.approvals.context(approval, actions=prototype.get("browser_actions", []))} if approval else {}

    async def resume(self, rid):
        from .candidate_final_recovery import require, scope
        active = self.store.get(rid, "recovery/active")
        if active:
            from . import final_task_repair
            owner = final_task_repair.owner(active)
            retained = self.store.get(rid, owner, {}) if owner else {}
            if retained.get("author"):
                return await final_task_repair.resume(self.engine, rid, active, parse_plan(self.store.get(rid, "plan")))
            from . import final_plan_transition
            transition = active.get("final_plan_transition")
            if not transition and active.get("failure", {}).get("evidence", {}).get("candidate_final_source"):
                transition = final_plan_transition.PREFIX + digest([
                    active["failure"]["evidence"]["candidate_final_source"], active.get("patch_permit") or active.get("permit")])
            if transition and self.store.get(rid, transition + "/activation"):
                return await final_plan_transition.resume(self.engine, rid, transition)
        value = require(self.engine, rid, FailureRecord.model_validate(active["failure"])) if active else None
        if value is not None:
            with scope(self.engine, value):
                return await self._resume(rid, final_source=value)
        if active and (failed_source := active.get("failure", {}).get("evidence", {}).get("candidate_environment_failure")):
            from .candidate_environment_failure import diagnosis_scope
            with diagnosis_scope(self.engine, rid, failed_source):
                return await self._resume(rid)
        return await self._resume(rid)

    async def _resume(self, rid, *, final_source=None):
        engine = self.engine
        active = self.store.get(rid, "recovery/active")
        if not active:
            return
        failure = FailureRecord.model_validate(active["failure"])
        plan_data = self.store.get(rid, "plan")
        plan = parse_plan(plan_data) if plan_data else None
        integration = self.store.root / "worktrees" / rid / "integration"
        task_state = self.store.get(rid, "develop/task/" + failure.task_id, {})
        work = Path(final_source["candidate"]["source"] if final_source else task_state.get("workspace", integration))
        if not work.is_dir():
            work = integration
        if not work.is_dir():
            raise StateConflict("Recovery workspace missing; restore the recorded worktree before continuing")
        from . import recording_recovery
        recording = await recording_recovery.prepare(engine, rid, active, failure, plan, work)
        capture_retry = (False if recording else
                         await self._capture_retry(rid, failure.evidence.get("checks", []), work))
        if capture_retry:
            active.pop("decision", None)
        if failure.component == "legacy_adapter" and failure.task_id and not active.get("evidence_reconciled"):
            task = next(t for t in plan.tasks if t.id == failure.task_id)
            commands = verification_commands(task.checks, work, plan.runtime_prepare)
            rows = [CheckResult.model_validate(c) for c in failure.evidence.get("checks", [])]
            source = tree_hash(work)
            if rows and any(c.source_hash != source for c in rows):
                raise StateConflict("Retained candidate changed since its recorded checks; preserve user changes before recovery")
            environment = await engine._environment(work, rid, plan)
            matching = {digest(c.model_dump()): c for c in commands}
            if (set(matching) != {row.command_hash for row in rows} or len(rows) != len(matching)
                    or any(row.command_hash not in matching or not assess_observation(
                        matching[row.command_hash], row, work, environment, engine.artifacts).valid for row in rows)):
                rows = await engine._run_checks(rid, commands, work, environment)
            engine._replan_checks(rid, "task/" + failure.origin_id, commands, rows, work, environment)
            failure.evidence["checks"] = [c.model_dump() for c in rows]
            active.update(failure=failure.model_dump(), evidence_reconciled=True, evidence_source_hash=source)
            self.store.checkpoints(rid, {"recovery/active": active,
                "develop/task/" + task.id: {**task_state, "workspace": str(work), "source_hash": source}})
        if active.get("evidence_source_hash") and active["evidence_source_hash"] != tree_hash(work):
            journal = self.store.get(rid, f"plan_revision/journal/{failure.id}/{active['attempt']}", {})
            document = work / "docs/aa2/plan.md"
            owned = False
            if active.get("decision", {}).get("action") == "plan_patch" and journal.get("phase") == "activated":
                from .plan_revision import require_original_patch_approval
                require_original_patch_approval(journal)
                if journal.get("output_protocol") == "workspace-files-v1":
                    from .plan_candidates import validate_integrated_source
                    if (journal.get("source_hash") == active["evidence_source_hash"]
                            and journal.get("integration") == str(work)):
                        # Native author output already crossed the exact Git
                        # handoff. Prove that full postimage instead of rendering
                        # or inserting a JSON document into the old source.
                        with self.store.connect() as db:
                            db.execute("BEGIN IMMEDIATE")
                            if (self.store.checkpoint_get_db(db, rid, f"plan_revision/journal/{failure.id}/{active['attempt']}") != journal
                                    or self.store.checkpoint_get_db(db, rid, "recovery/active") != active):
                                raise StateConflict("Recovery evidence source changed before plan handoff reconciliation")
                            try:
                                validate_integrated_source(self.store, rid, journal, work)
                            except StateConflict as exc:
                                raise StateConflict("Recovery evidence source changed; preserve the candidate before reassessing the decision") from exc
                            owned = True
                elif journal.get("plan", {}).get("output_protocol"):
                    raise StateConflict("Metadata plan recovery lacks its exact native activation journal")
                elif (document.is_file() and not document.is_symlink()
                        and document.read_text() == journal["plan"]["document"]):
                    preimages = ([journal["document_preimage"]] if "document_preimage" in journal else
                        [{"path": "docs/aa2/plan.md", "before": before, "mode": 0o644}
                         for before in (digest(journal["previous_plan"]["document"]), None)])
                    owned = any(prepared_before_hash(work, [item]) == active["evidence_source_hash"] for item in preimages)
            if not owned:
                raise StateConflict("Recovery evidence source changed; preserve the candidate before reassessing the decision")
        # A legacy plan hold constrains a plan action, not diagnosis or scoped repair.
        # Keep it journalled until the actual action is known.
        # Pending legacy questions are retired atomically with an effective permit.
        from .recovery import RecoveryDecision
        policy = engine.recovery_policy
        project = engine.contexts.build(work)
        failure = failure.model_copy(update={"evidence_refs": evidence_aliases(failure, project)})
        failure_data = failure.model_dump() if failure.reason_code else failure.model_dump(exclude={"reason_code"})
        active["failure"] = failure_data
        active.setdefault("evidence_source_hash", tree_hash(work))
        self.store.checkpoint(rid, "recovery/active", active)
        budget_key = "recovery/budgets/diagnosis/" + failure.origin_id
        budget = self.store.get(rid, budget_key,
            self.store.get(rid, "recovery/diagnosis/" + failure.id, {"round": 0}))

        if not active.get("decision") and not active.get("selection"):
            from .verification_recovery import launcher_path_repair, superseded_diagnosis
            path_repair = launcher_path_repair(engine, rid, failure, active, work)
            if path_repair:
                previous = superseded_diagnosis(engine, rid, active, failure)
                if previous is not False:
                    repair = RecoveryDecision(failure_id=failure.id, action="recheck", task_ids=[failure.task_id],
                        budget_owner=failure.origin_id, evidence_refs=failure.evidence_refs,
                        reason="使用已核对的候选依赖挂载路径重新执行未完成的 Playwright 检查")
                    _, permit = await policy.authorize(rid, failure, active, work, plan, repair,
                        operation="verification-launch-path-recheck", established=True, candidates={"recheck": repair})
                    outcome = {"status": "superseded_before_dispatch", "verification_launcher": path_repair}
                    updates = policy.completion_updates(rid, previous, outcome) if previous else {}
                    active.update(decision=repair.model_dump(), permit=permit, verification_launcher=path_repair)
                    self.store.checkpoints(rid, {**updates, "recovery/active": active})

        def recheck_identity():
            facts = [failure.origin_id, tree_hash(work), failure.evidence.get("commands"),
                [{k: c.get(k) for k in ("cwd", "argv", "environment_hash", "input_hash", "runtime_config_hash",
                    "checker_version", "capture_policy_hash")} for c in failure.evidence.get("checks", [])],
                policy_identity(self.store.root)]
            if active.get("verification_launcher"):
                facts.append(active["verification_launcher"])
            return digest(facts)

        def repeated_recheck():
            previous = self.store.get(rid, "recovery/rechecks/" + recheck_identity())
            return bool(previous and (previous.get("failure"), previous.get("attempt")) !=
                        (failure.id, active["attempt"]))

        if active.get("decision"):
            decision = RecoveryDecision.model_validate(active["decision"])
            if not active.get("permit"):
                decision, active["permit"] = await policy.authorize(rid, failure, active, work, plan, decision,
                    operation="legacy-dispatch", established=True, prerequisite_resolved=capture_retry,
                    force_decision=decision.action == "recheck" and repeated_recheck())
        else:
            if active.get("selection"):
                decision = RecoveryDecision.model_validate(active.pop("selection"))
                permit = active.pop("selection_permit")
            elif active.get("diagnosis_round"):
                decision = adjudicate(failure).model_copy(update={"action": "diagnose"})
                permit = active.get("diagnosis_permit")
            else:
                from .nested_pytest_recovery import PREFIX, REASON, recovery_proof, unused_decision_question
                proof = recovery_proof(engine, rid, failure, work) if not recording and engine.config.load().automation.enabled else None
                if proof:
                    from .recovery import RepairTarget
                    proof_key = PREFIX + digest(proof)
                    self.store.checkpoint(rid, proof_key, proof)
                    refs = [*failure.evidence_refs, proof_key]
                    correction = RecoveryDecision(failure_id=failure.id, action="repair", task_ids=[failure.task_id],
                        evidence_refs=refs, budget_owner=failure.origin_id, budget_owners=[failure.origin_id], reason=REASON,
                        repair_targets=[RepairTarget(task_id=failure.task_id, paths=[proof["target"]],
                            evidence_refs=refs, reason=REASON)])
                    _, permit = await policy.authorize(rid, failure, active, work, plan, correction,
                        operation="nested-pytest-root", established=True, candidates={"repair": correction},
                        supersede_keys=unused_decision_question(engine, rid, failure, active, budget["round"]))
                    self.store.checkpoint(rid, "recovery/active", {**active, "decision": correction.model_dump(), "permit": permit})
                    return
                suggested = adjudicate(failure, attempts=active["attempt"] - 1, recording=bool(recording))
                if failure.kind == "integration" and failure.evidence.get("baseline_refresh", {}).get("retained_candidate"):
                    suggested = suggested.model_copy(update={"action": "repair", "reason":
                        "控制器已保留冲突候选，在当前依赖基线按原任务范围修复"})
                if capture_retry:
                    suggested = suggested.model_copy(update={"action": "recheck", "reason": "Attachment capture configuration changed"})
                from .environment_plan_repair import is_gap as generator_input_gap
                corrections = {"plan_patch": suggested} if generator_input_gap(failure) else None
                decision, permit = await policy.authorize(rid, failure, active, work, plan, suggested,
                    operation=f"choose/{budget['round']}/{active.get('diagnosis_errors', 0)}",
                    candidates=corrections,
                    correction=active.get("diagnosis_errors", 0) == 1, prerequisite_resolved=capture_retry,
                    force_decision=failure.component == "preview_verification" or active.get("diagnosis_errors", 0) >= 2
                        or suggested.action == "recheck" and repeated_recheck())
            if decision.action == "diagnose":
                if not active.get("diagnosis_round"):
                    if tree_hash(work) != active["evidence_source_hash"]:
                        raise StateConflict("Recovery evidence source changed during diagnosis approval; preserve the candidate")
                    budget["round"] += 1
                    active.update(diagnosis_round=budget["round"], diagnosis_permit=permit)
                    self.store.checkpoints(rid, {budget_key: budget, "recovery/active": active,
                        "recovery/diagnosis/" + failure.id: {"round": budget["round"]}})
                policy.start(rid, permit)
                diagnosis_context = {
                    "controller_stage_contract": stage_contract(),
                    "review_kind": "recovery_diagnosis", "failure": failure_data,
                    "plan": plan_data, "project": project,
                    "specification": self.store.get(rid, "clarify"), "design": self.store.get(rid, "design"),
                    "prototype_approval": self.store.get(rid, "prototype_approval"),
                    "task_budgets": self.store.task_origin_state(rid),
                    "diagnosis_feedback": active.get("diagnosis_feedback"),
                    "current_issues": self.store.get(rid, "issues", {}),
                    "observations": self.store.get(rid, "recovery/observations/" + failure.origin_id, []),
                    "allowed_actions": policy.diagnosis_actions(rid, failure, work, plan),
                }
                if recording:
                    diagnosis_context['controller_recording_recovery'] = recording_recovery.context(recording)
                history = SourceHistory(engine)
                diagnosis_context["source_history"] = (history.collect_plan(rid, work, plan,
                    task_ids=[failure.task_id] if failure.task_id else None) if plan is not None
                    else history.collect_protected(rid, work))
                from .preview_evidence import PreviewEvidence
                if plan and plan.preview:
                    diagnosis_context["preview_contracts"] = PreviewEvidence(engine).contracts(rid, plan)
                progress_operation = f"recovery/diagnose/{failure.id}/{active['diagnosis_round']}"
                diagnosis_context.update(diagnosis_handoff(engine, rid, failure, permit, progress_operation, active["evidence_source_hash"]))
                progress_basis = policy.progress.diagnosis_basis(rid, failure, work, plan, progress_operation)
                diagnosis = policy.completed_diagnosis(rid, permit, failure, active, work, plan, allow_invalid=True)
                completed_diagnosis = diagnosis is not None
                completed_rejection = self._completed_rejection(rid, permit, progress_operation, f"recovery/diagnosis-rejections/{failure.id}/{active['diagnosis_round']}")
                schema_error = completed_rejection["validation_error"] if completed_rejection else None
                if diagnosis is None and completed_rejection is None:
                    diagnosis, schema_error = await self._diagnose(diagnosis_context,
                        work, rid, f"recovery/diagnose/{failure.id}/{active['diagnosis_round']}")
                if tree_hash(work) != active["evidence_source_hash"]:
                    raise StateConflict("Recovery evidence source changed during diagnosis; preserve the candidate")
                try:
                    if schema_error:
                        raise AA2Error(schema_error)
                    assessment_context = diagnosis_context
                    if completed_diagnosis and diagnosis.action in {"diagnose", "blocked"}:
                        # A validated inconclusive outcome remains a fact; it does not authorize another call.
                        assessment_context = {**diagnosis_context, "allowed_actions": {
                            **diagnosis_context["allowed_actions"], **policy.proposal_actions({
                                "diagnose": RecoveryDecision.model_validate(self.store.get(rid, permit)["action"])})}}
                    suggested = adjudicate(failure, attempts=active["attempt"] - 1, diagnosis=diagnosis,
                        plan=plan, evidence_context=assessment_context, workspace=work, recording=bool(recording))
                except AA2Error as exc:
                    rejection = completed_rejection or {"diagnosis": diagnosis.model_dump() if diagnosis else None, "validation_error": str(exc)}
                    rejected_round = active.pop("diagnosis_round")
                    active["diagnosis_feedback"] = rejection
                    active["diagnosis_errors"] = active.get("diagnosis_errors", 0) + 1
                    rejection_ref = f"recovery/diagnosis-rejections/{failure.id}/{rejected_round}"
                    self._reject_diagnosis(rid, permit, rejection,
                        updates={"recovery/active": active, rejection_ref: rejection},
                        owner=failure.origin_id, basis=progress_basis, operation=progress_operation,
                        evidence_ref=rejection_ref)
                    return
                outcome = {"status": "validated", "diagnosis": diagnosis.model_dump()}
                policy.progress.enroll_diagnosis(rid, failure.origin_id, progress_basis, progress_operation,
                    outcome, completed=completed_diagnosis)
                policy.complete(rid, permit, outcome)
                policy.progress.complete_diagnosis(rid, failure.origin_id, progress_basis, progress_operation, outcome)
                active.pop("diagnosis_feedback", None)
                active.pop("diagnosis_errors", None)
                suggested, assess = self._diagnosis_assessment(failure, suggested)
                decision, permit = await policy.authorize(rid, failure, active, work, plan, suggested,
                    operation=f"dispatch/{active['diagnosis_round']}", established=True,
                    diagnosis_assessment=assess, prerequisite_resolved=capture_retry,
                    force_decision=suggested.action == "recheck" and repeated_recheck())
                if decision.action == "diagnose":
                    active.pop("diagnosis_round")
                    active.update(selection=decision.model_dump(), selection_permit=permit)
                    self.store.checkpoint(rid, "recovery/active", active)
                    return
            active["permit"] = permit
        active["decision"] = decision.model_dump()
        active["actor"] = (self.store.get(rid, active.get("permit", ""), {}) or {}).get("actor", "rule")
        self.store.checkpoint(rid, "recovery/active", active)
        if final_source is not None and decision.action not in {"recheck", "diagnose", "blocked"}:
            if decision.action == "repair":
                from .candidate_final_recovery import reserve_task_repair
                reserve_task_repair(engine, rid, active, plan)
                from .final_task_repair import resume
                return await resume(engine, rid, active, plan)
            if decision.action == "plan_patch":
                from .final_plan_transition import prepare, reserve
                policy.start(rid, active.get("permit"))
                key, inputs = reserve(engine, rid, active, plan)
                if await prepare(engine, rid, active, plan, key, inputs) is None:
                    return
                from .final_plan_transition import resume
                return await resume(engine, rid, key)
            raise StateConflict("Final candidate recovery action needs its explicit owner continuation; preserve the decision and edited source")
        activated = decision.action == "plan_patch" and self.store.get(
            rid, f"plan_revision/journal/{failure.id}/{active['attempt']}", {}).get("phase") == "activated"
        retained_patch = decision.action == "plan_patch" and self.store.get(
            rid, f"plan_revision/journal/{failure.id}/{active['attempt']}")
        if not retained_patch:
            policy.start(rid, active.get("permit"))
        # Admission metadata never replaces the selected action or its existing permission.
        request_key = "recovery/correction-request/" + digest([failure.id, active["attempt"], decision.action])
        request = self.store.get(rid, request_key)
        if request is None and not activated:
            request = correction_request(self.store, rid, action=decision.action, reason=decision.reason,
                evidence_refs=decision.evidence_refs, permit=active.get("permit"))
            self.store.checkpoint(rid, request_key, request)
        if request and not activated:
            validate_correction_request(request, lambda key: self.store.get(rid, key), action=decision.action)
        active["correction_request"] = request
        if decision.action == "recheck":
            key = "recovery/rechecks/" + recheck_identity()
            reservation = {"failure": failure.id, "attempt": active["attempt"], "permit": active.get("permit")}
            updates = {"recovery/recheck-actions/" + digest([key, active.get("permit")]): reservation}
            if not self.store.get(rid, key):
                updates[key] = reservation
            active["recheck_reservation"] = key
            self.store.checkpoints(rid, {**updates, "recovery/active": active})
        self.store.event(rid, "recovery.decided", {**decision.model_dump(), "actor": active["actor"]})
        if final_source is not None and decision.action == "recheck":
            from .candidate_final_recovery import inspection_kind
            if inspection_kind(engine, final_source, failure.evidence["candidate_final_source"]):
                from .final_task_repair import resume
                return await resume(engine, rid, active, plan)
        if decision.action == "blocked":
            self._finish(rid, active, {}, successor=failure.model_dump())
            return
        if decision.action == "prototype_recheck":
            from .engine import Replan
            from .prototype_recheck import recheck_prototype
            try:
                successor = await recheck_prototype(engine, rid, work, active["permit"], failure)
            except Replan as exc:
                if exc.stage != "clarify":
                    raise
                # Rechecking evidence did not authorize editing requirements.
                # Retire that action atomically; the normal replan gate must
                # separately authorize the validated source clarification.
                self._finish(rid, active, {}, replan=(exc.stage, exc.reason))
                return
            if successor:
                self._finish(rid, active, {}, successor=successor.model_dump())
                return
            # Resume acceptance of the same candidate. Reuse production checks
            # only through the normal source/environment/report validity gate.
            key = "develop/task/" + failure.task_id
            saved = self.store.get(rid, key, {})
            refreshed = self.store.get(rid, "recovery/prototype-rechecks/" + digest(active["permit"]))
            updates = {key: {**saved, "phase": "tested", "recovery_permit": active["permit"],
                "implementation": ImplementationResult(summary="Retained candidate after prototype evidence refresh").model_dump(),
                "feedback": {**saved.get("feedback", {}), "controller_recovery": {**decision.model_dump(),
                    "prototype_browser_report": refreshed["report"], "independent_review": refreshed["review"]}}},
                "verify/identity": None}
            updates.update(policy.dispatch_updates(rid, active, [failure.task_id]))
            self._finish(rid, active, updates)
            return
        if decision.action == "preview_recheck":
            from .preview_evidence import PreviewEvidence
            successor = await PreviewEvidence(engine).recheck(rid, work, plan, active["permit"], failure)
            if successor:
                self._finish(rid, active, {}, successor=successor.model_dump())
                return
            key = "develop/task/" + failure.task_id
            saved = self.store.get(rid, key, {})
            refreshed = self.store.get(rid, "recovery/preview-rechecks/" + digest(active["permit"]))
            task = next(t for t in plan.tasks if t.id == failure.task_id)
            commands = {digest(c.model_dump()) for c in engine._task_commands(rid, task, work, plan)}
            updates = {key: {**saved, "phase": "tested", "recovery_permit": active["permit"],
                "implementation": ImplementationResult(summary="Retained candidate after production preview evidence collection").model_dump(),
                "preview_permit": active["permit"],
                "source_hash": refreshed["execution"]["source_hash"],
                "checks": [row for row in refreshed["checks"] if row["command_hash"] in commands],
                "feedback": {**saved.get("feedback", {}), "controller_recovery": {**decision.model_dump(),
                    "preview_report": refreshed["report"], "contract_comparison": refreshed["comparison"]}}},
                "verify/identity": None}
            updates.update(policy.dispatch_updates(rid, active, [failure.task_id]))
            self._finish(rid, active, updates)
            return
        if decision.action == "plan_patch":
            if not plan:
                raise AA2Error("No accepted plan exists to amend")
            if await self._patch(rid, active, failure, plan, integration):
                journal = self.store.get(rid, f"plan_revision/journal/{failure.id}/{active['attempt']}", {})
                active.setdefault("patch_permit", active.get("permit"))
                policy.complete(rid, active["patch_permit"], {"status": "applied", "plan_revision":
                    self.store.get(rid, "plan_revision/current", {}).get("revision")})
                # Renamed unfinished tasks and retained descendants also need a
                # permit after their baseline is refreshed, even without a new goal.
                targets = list(journal.get("affected", []))
                revised = parse_plan(self.store.get(rid, "plan"))
                if targets:
                    continuation = RecoveryDecision(failure_id=failure.id, action="repair", task_ids=targets,
                        budget_owner=failure.origin_id, budget_owners=sorted({t.origin_id or t.id for t in revised.tasks if t.id in targets}),
                        evidence_refs=failure.evidence_refs, reason="按已通过独立审查的局部计划修订实施并复验")
                    _, active["permit"] = await policy.authorize(rid, failure, active, integration, revised, continuation,
                        operation="patch-followup", established=True, candidates={"repair": continuation},
                        prerequisite_resolved=capture_retry)
                    self.store.checkpoint(rid, "recovery/active", active)
                updates = {"recovery/implementation_pending": True}
                for task_id in targets:
                    key = "develop/task/" + task_id
                    saved = self.store.get(rid, key, {})
                    updates[key] = {**saved, "recovery_permit": active.get("permit")}
                if targets:
                    updates.update(policy.dispatch_updates(rid, active, targets))
                self._finish(rid, active, updates)
            return
        if decision.action in STAGE_REENTRY_ACTIONS:
            self._finish(rid, active, {}, replan=(decision.action, decision.reason))
            pending = self.store.get(rid, "replanning/pending")
            self.store.checkpoint(rid, "replanning/pending", {**pending, "granted": True, "correction_permit": active.get("permit")})
            await engine._resume_replan(rid)
            return
        if decision.action not in {"repair", "recheck"}:
            raise AA2Error("Recovery has no executable action")
        if active.get("evidence_source_hash") and tree_hash(work) != active["evidence_source_hash"]:
            raise StateConflict("Recovery evidence source changed before dispatch; preserve the candidate")
        affected = descendants(plan, decision.task_ids) if plan else set()
        updates = {}
        done = set(self.store.get(rid, "develop/done", []))
        for task_id in affected:
            key = "develop/task/" + task_id
            saved = self.store.get(rid, key, {})
            state_key = "task_state/" + task_id
            state = self.store.get(rid, state_key, {"version": 1, "revision": 1})
            retained_repair = task_id not in decision.task_ids and state.get("implementation") == "needs_repair"
            repair = decision.action == "repair" and task_id in decision.task_ids or retained_repair
            accepted = task_id in done or bool(saved.get("commit"))
            if task_id not in decision.task_ids and not implemented_candidate(saved, accepted):
                continue  # Pending descendants still need their first implementation.
            state.update(implementation="needs_repair" if repair else ("accepted" if accepted else "pending"), evidence="stale")
            if accepted:
                state["revision"] += 1
                if saved.get("output_protocol") == "workspace-files-v1":
                    retained = {k: saved[k] for k in ("output_protocol", "candidate", "workspace", "source_hash",
                        "base", "contracts", "generation", "request", "implementation", "author_input") if k in saved}
                else:
                    retained = {k: saved[k] for k in ("workspace", "source_hash", "recovery_ref", "baseline")
                                if k in saved} if task_id not in done else {}
                saved = {**retained, "previous_evidence": saved}
            feedback = dict(saved.get("feedback", {}))
            if retained_repair:
                feedback["upstream_recovery"] = decision.model_dump()
            else:
                feedback.update(controller_recovery=decision.model_dump(), failure=failure.model_dump())
                method = self.store.get(rid, "repair/method/" + (active.get("permit") or ""))
                if method:
                    feedback["repair_assessment"] = method
            detection = feedback.get("failure", {})
            if detection.get("task_id") == task_id and detection.get("evidence", {}).get("checks"):
                feedback["checks"] = detection["evidence"]["checks"]
            updates[key] = {**saved, "phase": "rejected" if repair else "reverify", "revision": state["revision"],
                            "feedback": feedback,
                            "recovery_permit": saved.get("recovery_permit") if retained_repair else active.get("permit")}
            from .task_authority import is_reassessment
            if is_reassessment(failure) and task_id == failure.task_id:
                proof = failure.evidence["authority_reassessment"]
                if saved.get("workspace") != proof["workspace"] or tree_hash(work) != proof["source_hash"]:
                    raise StateConflict("Reassessed task source changed before fresh dispatch")
                updates[key]["source_hash"] = proof["source_hash"]
            if not repair:
                updates[key]["observation_id"] = ["recheck", failure.id, active["attempt"], task_id]
            if detection.get("task_id") == task_id and detection.get("evidence", {}).get("checks"):
                updates[key]["checks"] = detection["evidence"]["checks"]
            # Never replay a proposal that requested recovery, including its unapplied changes.
            if saved.get("output_protocol") != "workspace-files-v1":
                updates[key].pop("implementation", None)
            updates[key].pop("patch", None)
            updates[state_key] = state
        updates["develop/done"] = sorted(done - affected)
        updates["verify/identity"] = None
        if affected:
            updates["recovery/implementation_pending"] = True
        targets = [key.removeprefix("develop/task/") for key, value in updates.items()
                   if key.startswith("develop/task/") and value.get("recovery_permit") == active.get("permit")]
        updates.update(policy.dispatch_updates(rid, active, targets))
        self._finish(rid, active, updates)

    def _completed_rejection(self, rid, permit, operation, evidence_ref):
        previous = self.engine.recovery_policy.completed_outcome(rid, permit, action="diagnose")
        if not previous or previous.get("status") != "invalid":
            return None
        from .recovery_identity import binding_matches_failure
        receipt = self.store.get(rid, permit)
        frozen = self.store.get(rid, "recovery/invocation-inputs/" + digest(["recovery_diagnosis", operation]), {})
        context = frozen.get("context", {})
        request = context.get("diagnosis_request", {})
        binding = self.store.get(rid, permit.replace("/permits/", "/authorization-inputs/", 1), {})
        if (frozen.get("source_hash") != receipt["source_hash"] or request.get("permit") != permit
                or request.get("action") != "diagnose"
                or any(request.get(name) != receipt[name] for name in ("owner", "cycle_id", "source_hash", "plan_hash"))
                or digest(context.get("plan")) != receipt["plan_hash"]
                or not binding_matches_failure(binding, context.get("failure", {}))):
            raise StateConflict("Completed diagnosis rejection lost its frozen input binding")
        rejection = previous.get("feedback")
        if (not isinstance(rejection, dict) or not isinstance(rejection.get("validation_error"), str)
                or not rejection["validation_error"] or self.store.get(rid, evidence_ref) != rejection):
            raise StateConflict("Completed diagnosis rejection proof is missing or changed")
        return rejection

    def _reject_diagnosis(self, rid, permit, rejection, *, updates, owner, basis, operation, evidence_ref):
        policy = self.engine.recovery_policy
        previous = policy.completed_outcome(rid, permit, action="diagnose")
        outcome = {"status": "invalid", "feedback": rejection}
        event = None
        if previous is None:
            if permit:
                saved = self.store.get(rid, permit)
                updates[permit] = {**saved, "phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome)}
        elif previous.get("status") == "invalid" and previous != outcome:
            raise StateConflict("Completed diagnosis rejection cannot be overwritten")
        # Previously validated receipts/enrollments are immutable even when a
        # later eligibility check rejects them; never double-count that operation.
        if basis is not None and (previous is None or previous.get("status") == "invalid"):
            progress, event = policy.progress.rejection_updates(rid, owner, basis, operation, outcome,
                evidence_ref, completed=previous is not None)
            updates.update(progress)
        # Phase, original rejection, permit and progress are one transaction:
        # no cleared round can escape its completion or no-progress accounting.
        self.store.checkpoints(rid, updates)
        if event:
            self.store.event(rid, "recovery.no_progress", event)
        if previous is not None:
            self.store.event(rid, "recovery.diagnosis_rejected", {"permit": permit,
                "reason": rejection["validation_error"], "previous_outcome_preserved": True})

    async def _diagnose(self, context, work, rid, key):
        rejection_key = "recovery/diagnosis-transport-rejection/" + key
        inputs_key = "recovery/invocation-inputs/" + digest(["recovery_diagnosis", key])
        saved = self.store.get(rid, rejection_key)
        if saved is not None:
            if saved["input_hash"] != digest(self.store.get(rid, inputs_key, context)):
                raise StateConflict("Completed diagnosis rejection inputs changed")
            return None, saved["validation_error"]
        try:
            catalog = controller_context_catalog(context)
            with diagnosis_source(self.engine, rid, work, context["failure"], key) as access:
                return await self.engine._invoke("recovery_diagnosis", {**context,
                    "evidence_reference_contract": catalog.contract(context)}, Diagnosis, work, rid, key, fresh=True,
                    workspace_access=access), None
        except InvalidEvidenceReference as exc:
            message = str(exc)
        except InvalidStructuredResponse:
            message = "诊断返回格式不符合 Diagnosis schema；请按请求的完整结构修正。"
        # An invalid completed output is not a successful invocation. Persist
        # only safe controller feedback so an interrupted handoff cannot rerun it.
        self.store.checkpoint(rid, rejection_key, {"version": 1, "validation_error": message,
            "input_hash": digest(self.store.get(rid, inputs_key, context))})
        return None, message

    @staticmethod
    def _diagnosis_assessment(failure, suggested):
        # An inconclusive model diagnosis cannot declare a human-only boundary.
        # Controller resource/collection guards remain authoritative.
        assess = suggested.action in {"diagnose", "blocked"} and adjudicate(failure).action != "blocked"
        if assess:
            suggested = suggested.model_copy(update={"action": "diagnose"})
        return suggested, assess

    @staticmethod
    def _summary(failure, active):
        evidence = failure.evidence
        feedback = evidence.get("feedback", {})
        return failure_summary(check_rows(evidence),
            candidate_error=evidence.get("candidate_error", feedback.get("candidate_error")),
            validation_error=evidence.get("validation_error", feedback.get("validation_error")),
            review=evidence.get("review", feedback.get("review")),
            environment_error=evidence.get("environment_error", feedback.get("environment_error")),
            diagnosis_feedback=active.get("diagnosis_feedback"))

    async def _grant(self, rid, key, reason):
        prior = self.store.decision_questions(rid, [key])
        if not prior or prior[0]["answer"] is None:
            raise RecoveryStopped("交付诊断已达到授权边界或修正后仍未通过校验。请核对交付记录和诊断结果。",
                                  reason_code="delivery_diagnosis", retire=[q["id"] for q in prior])
        previous = self.store.question(prior[0]["id"])
        await self.engine._ask(rid, key, previous["prompt"], previous["artifact_hash"], previous["interaction"])

    def _finish(self, rid, active, updates, *, replan=None, successor=None):
        # State transition and completion receipt share a SQLite transaction.
        pending = self.store.get(rid, "replanning/pending")
        permit_key = active.get("permit")
        permit = self.store.get(rid, permit_key) if permit_key else None
        later_observation = {}
        if permit and (successor is not None or replan is not None):
            outcome = {"status": "rejected" if successor is not None else "gate_requested",
                       "evidence": "recovery/completed/" + active["failure"]["id"] + f"/{active['attempt']}"}
            if permit.get("phase") == "completed":
                # Reassessment after activation is a new observation, not a
                # retroactive rejection of an already applied operation.
                self.engine.recovery_policy.completed_outcome(rid, permit_key)
                later_observation = {"later_observation": {"permit": permit_key,
                    "original_outcome_hash": digest(permit.get("outcome", {})), "disposition": outcome}}
            else:
                cycle_key = "recovery/cycles/" + permit["cycle_id"]
                cycle = self.store.get(rid, cycle_key)
                updates = {**updates, permit_key: {**permit, "phase": "completed", "outcome": outcome},
                           cycle_key: {**cycle, "phase": "completed", "outcomes": outcome}}
        previous_tasks = {key: self.store.get(rid, key) for key in updates if key.startswith("develop/task/")}
        self.store.finish_recovery(rid, {**updates, "recovery/active": None,
            f"recovery/completed/{active['failure']['id']}/{active['attempt']}": {
                **active, "phase": "dispatched", "legacy_pending": pending, "previous_tasks": previous_tasks,
                **later_observation},
            "replanning/pending": None}, pending, replan=replan, successor=successor)

    async def _patch(self, rid, active, failure, plan, work, *, final_transition=None, defer_activation=False):
        from .plan_candidates import (
            PlanCandidates,
            finish_handoff,
            validate_candidate_journal,
            validate_snapshot,
        )
        from .plan_proposals import (
            PROTOCOL_KEY,
            EvidencePlanMetadata,
            EvidencePlanPatch,
            materialize,
            record_materialization,
        )
        from .plan_proposals import current_protocol as current_proposal_protocol
        from .plan_proposals import protocol as proposal_protocol
        engine = self.engine
        identity = f"{failure.id}/{active['attempt']}"
        journal_key = "plan_revision/journal/" + identity
        journal = self.store.get(rid, journal_key)
        final_binding, final_view = None, None
        if final_transition:
            from .final_plan_transition import plan_input
            final_binding, final_view = plan_input(engine, rid, final_transition)
            if journal and journal.get("final_source_input") != final_binding:
                raise StateConflict("Plan journal lost its exact unaccepted final source")
        plans = PlanCandidates(engine)
        from .environment_plan_repair import is_gap as generator_input_gap, require_source as require_generator_source
        generator_gap = failure.evidence if generator_input_gap(failure) else None
        if generator_gap and journal is None:
            require_generator_source(engine, rid, failure, plan)
        from . import recording_recovery
        recording = recording_recovery.current(engine, rid, failure.task_id) if failure.task_id else None
        recording_proof = self.store.get(rid, active.get('permit', ''), {}).get('recording') if recording else None
        if recording and not recording_proof:
            raise StateConflict('Recording PlanPatch requires its restricted permit')
        if journal:
            from .plan_revision import require_original_patch_approval
            require_original_patch_approval(journal)
            validate_candidate_journal(self.store, rid, journal, lambda key: self.store.get(rid, key))
            if defer_activation:
                if journal["phase"] != "prepared":
                    raise StateConflict("Deferred plan preparation cannot reinterpret an activated journal")
                return True
            if journal["phase"] != "activated" and (tree_hash(work) != journal["source_hash"]
                    or git(work, "rev-parse", "HEAD") != journal["base_commit"]):
                raise StateConflict("Integration changed before patch activation; preserved journal requires reconciliation")
            if journal["phase"] != "activated":
                for snapshot in journal.get("snapshots", {}).values():
                    validate_snapshot(self.store, rid, snapshot)
            elif (journal["plan"] != self.store.get(rid, "plan")
                    or self.store.get(rid, "plan_revision/current", {}).get("revision") != journal["base_revision"] + 1
                    or self.store.get(rid, f"plan_revision/history/{journal['base_revision']}", {}).get("plan") != journal["previous_plan"]):
                raise StateConflict("Retained activation no longer matches its original plan and history")
            if not journal["review"].get("authority") and not journal.get("authority_reassessment"):
                from .evidence_admission import admission_context, validate_obligations
                from .models import ReviewResult
                candidate = parse_plan(journal["plan"])
                review_context = {**admission_context(lambda key: self.store.get(rid, key),
                    shared_browsers=engine.config.load().shared_cache.enabled),
                    "review_kind": "plan_patch", "plan": journal["plan"],
                    "patch": journal["patch"], "previous_plan": journal["previous_plan"],
                    "failure": failure.model_dump(), "project": engine.contexts.build(work),
                    "feedback": {"legacy_review": journal["review"], "journal_phase": journal["phase"],
                        "instruction": "Reassess the exact retained old/new contract under current sources. "
                            "Do not regenerate or fabricate earlier approval. A prepared candidate still requires "
                            "all original activation gates; an activated contract is not activated again."}}
                review_context["unsupported_evidence_obligations"] = (
                    validate_obligations(candidate, review_context) if candidate.evidence_contract else [])
                verdict = await engine._invoke("review", review_context, ReviewResult, work, rid,
                    journal_key + "/authority-reaudit", fresh=True)
                if not verdict.approved:
                    self._reject_patch(rid, active, failure, identity,
                        {"patch": journal["patch"], "patch_review": verdict.model_dump(),
                         "validation_error": "Retained contract failed current authority review"})
                    return False
                journal["authority_reassessment"] = {**engine.authority.receipt(rid, verdict.model_dump()),
                    "phase": journal["phase"], "journal": journal_key, "permit": active.get("permit")}
                self.store.checkpoint(rid, journal_key, journal)
            if journal["phase"] != "activated":
                engine.recovery_policy.adopt_prepared_authority(rid, active, failure, journal_key)
                engine.recovery_policy.start(rid, active.get("permit"))
            elif self.store.get(rid, "authority/protocol"):
                engine.authority.patch_transition(rid, active, failure)
            self.store.activate_plan_patch(rid, identity)
            if journal.get("output_protocol") == "workspace-files-v1":
                finish_handoff(self.store, rid, work)
            return True
        # Charge only an actual amendment, retaining the historical progress barrier.
        pending = self.store.prepare_replan(rid, "plan", active["decision"]["reason"])
        if pending["reason"] != active["decision"]["reason"]:
            pending = {**pending, "reason": active["decision"]["reason"], "legacy_request": pending,
                       "stage": "plan", "granted": False}
            self.store.checkpoint(rid, "replanning/pending", pending)
        if failure.evidence.get("checks"):
            pending["verification_recheck"] = {"checks": failure.evidence["checks"]}
            self.store.checkpoint(rid, "replanning/pending", pending)
        baseline_key = "recovery/patch-baseline/" + identity
        baseline = self.store.get(rid, baseline_key)
        if baseline is None:
            baseline = {"source_hash": tree_hash(work), "base_commit": git(work, "rev-parse", "HEAD")}
            self.store.checkpoint(rid, baseline_key, baseline)
        # Intent precedes every controller-owned Git mutation. Reconcile it before
        # comparing the baseline, including interruption immediately after commit.
        snapshot_key = "recovery/patch-snapshots/" + identity
        saved_snapshots = self.store.get(rid, snapshot_key, {})
        for snapshot in saved_snapshots.values():
            if snapshot.get("output_protocol") == "workspace-files-v1":
                validate_snapshot(self.store, rid, snapshot)
                continue
            path = Path(snapshot["workspace"])
            if not snapshot.get("commit"):
                snapshot["commit"] = engine.workspaces.finish_checkpoint(path, snapshot["intent"])
            if path.resolve() == work.resolve():
                baseline["base_commit"] = snapshot["commit"]
        self.store.checkpoints(rid, {snapshot_key: saved_snapshots, baseline_key: baseline})
        await engine._grant_replan(rid, pending)
        revision = self.store.get(rid, "plan_revision/current", {}).get("revision", 1)
        def unchanged(proposal):
            if final_transition:
                from .final_plan_transition import plan_input
                if plan_input(engine, rid, final_transition)[0] != final_binding:
                    raise StateConflict("Final source changed during plan amendment")
            if tree_hash(work) != baseline["source_hash"] or git(work, "rev-parse", "HEAD") != baseline["base_commit"]:
                self.store.checkpoint(rid, "recovery/patch-drift/" + identity, {**baseline, **proposal})
                raise StateConflict("Integration baseline changed during plan amendment; preserved proposal requires reconciliation")
        unchanged({"phase": "approved"})
        context_key = "recovery/patch-context/" + identity
        recovery_context = self.store.get(rid, context_key)
        if recovery_context is None:
            targets = set(active["decision"].get("task_ids", []))
            if failure.task_id:
                targets.add(failure.task_id)
            request = active.get("correction_request") or correction_request(self.store, rid,
                action="plan_patch", reason=active["decision"]["reason"], evidence_refs=failure.evidence_refs,
                permit=active.get("permit"))
            capture = self.store.get(rid, "capture")
            from .collection import capture_contract
            from .evidence_admission import admission_context
            legacy_call = self.store.get(rid, "invocation/recovery/patch/" + identity, {}).get("result")
            recovery_context = {PROTOCOL_KEY: proposal_protocol(None if legacy_call else "workspace-files-v1"),
                                "controller_attachment_capture": capture_contract(self.store.root),
                                **admission_context(lambda key: self.store.get(rid, key),
                                                  shared_browsers=engine.config.load().shared_cache.enabled),
                                "controller_correction_contract": correction_contract(),
                                "correction_request": request, "original_capture": capture,
                                "original_requirements": engine.artifacts.read(capture["artifact"]) if capture else None,
                                "controller_stage_contract": stage_contract(), "recovery_decision": active["decision"], "design": self.store.get(rid, "design"),
                                **({"generator_input_gap": generator_gap,
                                    "generator_input_instruction": "Only add the listed generated paths to the existing task check inputs. "
                                    "Keep commands, tasks and scopes intact. Synchronize the value of existing evidence obligations "
                                    "for checks whose inputs change, preserving all other fields."} if generator_gap else {}),
                                "source_history": SourceHistory(engine).collect_plan(
                                    rid, work, plan, task_ids=targets or None)}
            # Author and reviewer must share the same selected recovery objective
            # and evidence, including after snapshot creation or interruption.
            method = self.store.get(rid, "repair/method/" + (active.get("permit") or ""))
            if method:
                recovery_context["repair_assessment"] = method
            self.store.checkpoint(rid, context_key, recovery_context)
        if ("controller_stage_contract" in recovery_context
                and not current_stage_contract(recovery_context["controller_stage_contract"])):
            raise StateConflict("Controller stage contract changed; preserve the frozen plan amendment for reconciliation")
        if recovery_context.get("correction_request"):
            validate_correction_request(recovery_context["correction_request"],
                lambda key: self.store.get(rid, key), action="plan_patch")
        from .evidence_admission import (
            admission_record,
            validate_admission_review,
            validate_obligations,
        )
        from .plan_revision import EvidencePatchReview
        patch_context = {**recovery_context, "plan_patch": True, "base_revision": revision,
            "controller_authority_scope": engine.authority.author_scope(rid, "plan"),
            "plan": plan.model_dump(), "failure": failure.model_dump(), "task_origins": self.store.task_origin_state(rid),
            "specification": self.store.get(rid, "clarify"), "project": engine.contexts.build(work)}
        if final_binding:
            patch_context["retained_candidates"] = {"final_source": final_view}
            patch_context["final_source_input"] = final_binding
        if recording:
            patch_context['controller_recording_recovery'] = recording_recovery.context(recording)
            patch_context['recording_patch_constraint'] = (
                'Only formal acceptance mappings for this task file-attachment method may change. '
                'Keep checks, inputs/outputs, test minima, paths, dependencies, other tasks and preview identical. '
                'Synchronize only the same evidence obligation value; keep identity, user origin, requirement IDs, '
                'capability and stages. Adopted design methods remain binding; PlanPatch cannot override them.')
        if PROTOCOL_KEY in recovery_context:
            if not current_proposal_protocol(recovery_context[PROTOCOL_KEY]):
                raise StateConflict("Unsupported frozen plan proposal protocol; retain the original request")
            patch_context["plan_proposal_base"] = {"plan_hash": digest(plan.model_dump()),
                "evidence_hash": digest(plan.evidence_contract.model_dump() if plan.evidence_contract else None),
                "obligation_hashes": [{"id": row.id, "hash": digest(row.model_dump())}
                                     for row in plan.evidence_contract.obligations] if plan.evidence_contract else []}
        patch_context["evidence_reference_contract"] = controller_context_catalog(
            patch_context, provenance={"patch": "proposal"}).contract(patch_context)
        progress_key = "recovery/patch-progress-basis/" + identity
        if self.store.get(rid, progress_key) is None:
            progress_context = {**patch_context, "prototype_approval": self.store.get(rid, "prototype_approval")}
            progress_source = tree_hash(work)
            if final_transition:
                frozen = self.store.get(rid, final_transition)
                progress_context = engine.recovery_policy.progress.inputs(
                    rid, failure, Path(frozen["snapshot"]["candidate"]["source"]), plan)
                progress_source = frozen["snapshot"]["source_hash"]
            self.store.checkpoint(rid, progress_key, engine.recovery_policy.progress.basis(
                progress_context, progress_source, "plan_patch"))
        metadata = recovery_context.get(PROTOCOL_KEY, {}).get("output_protocol") == "workspace-files-v1"
        schema = EvidencePlanMetadata if metadata else EvidencePlanPatch if PROTOCOL_KEY in recovery_context else PlanPatch
        candidate_pending = None
        if metadata:
            proposal, candidate_ref, candidate_pending = await plans.author(
                rid, identity, work, patch_context, permit=active.get("permit"))
            author_work = Path(candidate_ref.source)
        else:
            proposal = await engine._invoke("plan", patch_context, schema, work, rid,
                "recovery/patch/" + identity, fresh=True, _persisted_only=True)
            author_work = work
        proposal = schema.model_validate(proposal.model_dump())
        unchanged({"proposal": proposal.model_dump()})
        materialization = None
        patch = proposal
        try:
            if schema in {EvidencePlanPatch, EvidencePlanMetadata}:
                patch = materialize(proposal, plan, patch_context)
                if metadata:
                    materialization = plans.materialization(rid, identity, candidate_pending, plan,
                        proposal, patch, patch_context, baseline["source_hash"])
                else:
                    materialization = record_materialization(engine.artifacts, "recovery/patch/" + identity,
                        baseline["source_hash"], plan, proposal, patch, patch_context)
                    materialization_key = "recovery/patch-materialization/" + identity
                    saved = self.store.get(rid, materialization_key)
                    if saved is not None and saved != materialization:
                        raise StateConflict("Frozen plan materialization changed")
                    self.store.checkpoint(rid, materialization_key, materialization)
            if patch.evidence_contract is None:
                raise AA2Error("New plan patch requires a complete evidence_contract; preserve and formally regenerate the proposal")
            validate_timing_references(patch, patch_context)
            validate_contract_references(patch, patch_context)
            coverage_verified = False
            if plan.mode == "verification_only":
                from .requirements import validate_coverage
                from .verification import passed
                assessment = parse_intake(self.store.get(rid, "clarify"))
                checks = assessment.verification or engine.config.load().verification
                if metadata:
                    from .candidate_workspace import execution_scope
                    final_ref, environment = await engine._candidate_environment(candidate_ref, rid, plan, patch_context)
                    if final_ref != candidate_ref:
                        candidate_pending = plans.environment_outcome(rid, candidate_pending, final_ref)
                        candidate_ref = final_ref
                        proposal = EvidencePlanMetadata.model_validate(candidate_pending["proposal"])
                        patch = materialize(proposal, plan, patch_context)
                        materialization = plans.materialization(rid, identity, candidate_pending, plan,
                            proposal, patch, patch_context, baseline["source_hash"])
                    binding = engine.authoring.candidates.execution_binding(candidate_ref, checks, environment=environment.execution_binding())
                    with execution_scope(binding, engine.authoring.candidates):
                        evidence = await engine._run_checks(rid, checks, author_work, environment) if checks else []
                        engine._replan_checks(rid, "coverage", checks, evidence, author_work, environment)
                else:
                    environment = await engine._environment(work, rid, plan)
                    evidence = await engine._run_checks(rid, checks, work, environment) if checks else []
                    engine._replan_checks(rid, "coverage", checks, evidence, work, environment)
                satisfied, _ = validate_coverage(assessment, author_work)
                coverage_verified = satisfied and bool(evidence) and passed(evidence)
                self.store.checkpoint(rid, "coverage_checks", [r.model_dump() for r in evidence])
            from .review_authority import plan_source_correction
            candidate, affected, reopen = apply_patch(plan, patch, revision, {failure.id},
                self.store.get(rid, "task_origins", {}), coverage_verified=coverage_verified,
                source_correction=plan_source_correction(lambda name: self.store.authority_get(rid, name), plan),
                recording_scope=recording, generator_gap=generator_gap)
            if recording:
                recording_recovery.validate_patch(recording, plan, patch, candidate, affected, reopen)
            unsupported = validate_obligations(candidate, patch_context)
            for task in candidate.tasks:
                verification_commands(task.checks, author_work, candidate.runtime_prepare)
            verification_commands([*candidate.final_checks, *candidate.runtime_probes], author_work, candidate.runtime_prepare, prepare_all=True)
        except StateConflict:
            # An unknown environment or damaged controller receipt is not a
            # rejected model proposal and cannot authorize another attempt.
            raise
        except AA2Error as exc:
            self._reject_patch(rid, active, failure, identity, {"patch": patch.model_dump(), "validation_error": str(exc)})
            return False
        snapshots, candidates = {}, {}
        def retain_candidates(task_ids):
            for task_id in task_ids:
                saved = self.store.get(rid, "develop/task/" + task_id, {})
                if saved.get("output_protocol") == "workspace-files-v1":
                    snapshot, project = plans.snapshot_task(rid, task_id, saved)
                    if task_id in saved_snapshots and saved_snapshots[task_id] != snapshot:
                        raise StateConflict("Retained task snapshot changed during plan review")
                    snapshots[task_id] = saved_snapshots[task_id] = snapshot
                    self.store.checkpoint(rid, snapshot_key, saved_snapshots)
                    candidates[task_id] = {"state": saved, "project": project}
                    continue
                path = Path(saved["workspace"]) if saved.get("workspace") else None
                if path and path.is_dir():
                    if saved.get("source_hash") and tree_hash(path) != saved["source_hash"]:
                        raise StateConflict("Task source changed before plan amendment; preserve user changes and reconcile first")
                    ref = f"refs/aa2/{rid}/plan-patches/{revision}/{task_id}"
                    snapshot = saved_snapshots.get(task_id)
                    if snapshot is None:
                        snapshot = {"workspace": str(path), "ref": ref, "source_hash": tree_hash(path),
                                    "intent": engine.workspaces.checkpoint_intent(path, ref)}
                        saved_snapshots[task_id] = snapshot
                        self.store.checkpoint(rid, snapshot_key, saved_snapshots)
                    if not snapshot.get("commit"):
                        snapshot["commit"] = engine.workspaces.finish_checkpoint(path, snapshot["intent"])
                    snapshots[task_id] = snapshot
                    if path.resolve() == work.resolve():
                        baseline["base_commit"] = snapshot["commit"]
                    self.store.checkpoints(rid, {snapshot_key: saved_snapshots, baseline_key: baseline})
                    candidates[task_id] = {"state": saved, "project": engine.contexts.build(path)}
        retain_candidates(affected | set(patch.remove_tasks))
        review_context = {**recovery_context, "review_kind": "plan_patch",
            "unsupported_evidence_obligations": unsupported, "evidence_candidate_hash": digest(candidate.model_dump()), "previous_plan": plan.model_dump(),
            "patch": patch.model_dump(), "plan": candidate.model_dump(), "failure": failure.model_dump(),
            "retained_candidates": candidates,
            "affected": sorted(affected), "reopen": sorted(reopen), "specification": self.store.get(rid, "clarify"),
            "project": plans.project(candidate_pending) if metadata else engine.contexts.build(work)}
        if final_binding:
            review_context["retained_candidates"] = {**candidates, "final_source": final_view}
            review_context["final_source_input"] = final_binding
        if materialization:
            candidate_artifact = engine.artifacts.put(candidate.model_dump(), "materialized_plan_candidate")
            review_context.update(plan_patch_proposal=proposal.model_dump(),
                                  plan_patch_materialization=materialization,
                                  plan_materialized_candidate=candidate_artifact)
        review_context["evidence_reference_contract"] = controller_context_catalog(
            review_context, provenance={"patch": "proposal", "plan": "proposal"}).contract(review_context)
        if recording:
            review_context['controller_recording_recovery'] = recording_recovery.context(recording)
            review_context['recording_review_binding'] = recording_recovery.review_binding(recording,
                baseline['source_hash'], plan, {'patch': patch.model_dump(), 'plan': candidate.model_dump()}, phase='plan_patch')
            review_context['recording_review_instruction'] = (
                'Independently prove this is only an attachment representation/method expression correction. '
                'Preserve business evidence, user origin and adopted upstream methods; a plan cannot repeal design. '
                'All commands/test execution/assertions/viewports/required actual files must remain.')
        review_schema = recording_recovery.RecordingPatchReview if recording else EvidencePatchReview
        if metadata:
            result = await plans.review(rid, candidate_pending, review_context, review_schema, "recovery/patch-review/" + identity)
        else:
            result = await engine._invoke("review", review_context, review_schema,
                work, rid, "recovery/patch-review/" + identity, fresh=True)
        review = result.review if recording else result
        if recording:
            try:
                recording_recovery.require_review(result.model_dump(), review_context['recording_review_binding'])
            except AA2Error as exc:
                self._reject_patch(rid, active, failure, identity, {'patch': patch.model_dump(),
                    'patch_review': review.model_dump(), 'recording_review': result.model_dump(), 'validation_error': str(exc)})
                return False
        review_context = engine.authority.context(rid, review, review_context)
        unchanged({"patch": patch.model_dump(), "review": review.model_dump()})
        try:
            validate_admission_review(candidate, review, review_context)
        except HumanIntervention:
            self.store.checkpoint(rid, "evidence_admission/blocked", {
                "patch": patch.model_dump(), "plan": candidate.model_dump(), "review": review.model_dump(),
                "context": review_context})
            raise
        except AA2Error as exc:
            self._reject_patch(rid, active, failure, identity, {"patch": patch.model_dump(),
                "patch_review": review.model_dump(), "validation_error": str(exc)})
            return False
        if not review.approved:
            # Preserve both the rejected proposal and its review. A new bounded
            # diagnosis decides what to do; replaying this cached patch cannot help.
            self._reject_patch(rid, active, failure, identity, {"patch": patch.model_dump(), "patch_review": review.model_dump()})
            return False
        try:
            validate_timing_review(patch, review, review_context)
            validate_contract_review(patch, review, review_context)
        except AA2Error as exc:
            self._reject_patch(rid, active, failure, identity, {"patch": patch.model_dump(),
                "patch_review": review.model_dump(), "validation_error": str(exc)})
            return False
        from .check_production import additional_affected
        closure_affected = additional_affected(plan, candidate, review_context.get("accepted_check_production"),
                                              review.evidence_assessment.check_production)
        retain_candidates(closure_affected - affected)
        affected |= closure_affected
        if recording:
            try:
                recording_recovery.validate_patch(recording, plan, patch, candidate, affected, reopen)
            except AA2Error as exc:
                self._reject_patch(rid, active, failure, identity, {'patch': patch.model_dump(),
                    'patch_review': review.model_dump(), 'validation_error': str(exc)})
                return False
        for task_id, snapshot in snapshots.items():
            validate_snapshot(self.store, rid, snapshot)
        document = work / "docs/aa2/plan.md"
        journal = {"version": 1, "phase": "prepared", "base_revision": revision, "previous_plan": plan.model_dump(),
            "plan": candidate.model_dump(), "patch": patch.model_dump(), "review": review.model_dump(),
            "affected": sorted(affected), "reopen": sorted(reopen), "reason": patch.reason,
            "snapshots": snapshots, **baseline, **({"generator_input_gap": generator_gap} if generator_gap else {}),
            "document_preimage": {"path": "docs/aa2/plan.md", "before": digest(document.read_bytes()) if document.is_file() else None,
                                  "mode": document.stat().st_mode & 0o7777 if document.is_file() else 0o644}}
        if materialization:
            journal["proposal_materialization"] = materialization
            journal["materialized_candidate"] = candidate_artifact
        coverage_receipt = ({"verified": coverage_verified, "checks_hash": digest(self.store.get(rid, "coverage_checks"))}
                            if plan.mode == "verification_only" else None)
        journal["evidence_admission"] = admission_record(candidate, review, review_context,
            previous=plan, patch=patch, affected=affected, reopen=reopen, coverage=coverage_receipt)
        if patch.timing_corrections:
            if "controller_stage_contract" in recovery_context:
                journal["controller_stage_contract"] = recovery_context["controller_stage_contract"]
            journal["timing_review_binding"] = timing_review_binding(
                journal["previous_plan"], journal["patch"], journal["plan"], journal["review"],
                journal.get("controller_stage_contract"))
        if patch.contract_corrections:
            journal["version"] = 3
            if plan.mode == "verification_only":
                journal["contract_coverage"] = {"verified": coverage_verified,
                    "checks_hash": digest(self.store.get(rid, "coverage_checks"))}
            journal["correction_request"] = recovery_context["correction_request"]
            # Replay the exact role-specific inputs admitted above. In particular,
            # author.plan is accepted fact; reviewer.plan/patch are proposals.
            journal["contract_author_context"] = (plans.author_receipts(rid, candidate_pending)["authoring"]["context"]
                                                   if metadata else patch_context)
            journal["contract_review_context"] = review_context
            journal["contract_review_binding"] = contract_review_binding(journal)
        if recording:
            journal['recording'] = recording_proof
            journal['recording_review'] = result.model_dump()
        if metadata:
            journal.update(plans.accept(rid, candidate_pending, candidate, review))
        if final_binding:
            unchanged({"phase": "reviewed"})
            journal["final_source_input"] = final_binding
            journal["final_source_review"] = engine.artifacts.put(
                review_context["retained_candidates"], "plan_retained_candidates")
        self.store.checkpoint(rid, journal_key, journal)
        if defer_activation:
            return True
        self.store.activate_plan_patch(rid, identity)
        # A derived document is written only after activation. Startup materializes
        # it again from the accepted plan; the journal is the recovery authority.
        materialize_plan(self.store, rid, work, candidate)
        return True

    def _reject_patch(self, rid, active, failure, identity, evidence):
        if failure.evidence.get("candidate_final_source"):
            from .final_plan_transition import reject
            return reject(self.engine, rid, active, failure, identity, evidence)
        key = "recovery/patch-rejection/" + identity
        self.store.checkpoint(rid, key, evidence)
        if (any(evidence.get("patch", {}).get(k) for k in ("timing_corrections", "contract_corrections", "evidence_contract"))
                or self.store.get(rid, "recovery/patch-context/" + identity, {}).get("controller_evidence_capabilities")):
            basis = self.store.get(rid, "recovery/patch-progress-basis/" + identity)
            if basis:
                self.engine.recovery_policy.progress.record(rid, failure.origin_id, "plan_patch", basis,
                    "recovery/patch/" + identity, {"status": "rejected", "evidence_ref": key})
        successor = failure.model_copy(update={"evidence": {**failure.evidence, **evidence},
            "evidence_refs": [*failure.evidence_refs, key]})
        self._finish(rid, active, {}, successor=successor.model_dump())
