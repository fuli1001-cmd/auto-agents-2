"""Resume schema-invalid proposals through the shared action policy, without recursive decisions."""
from __future__ import annotations

from .errors import InvalidStructuredResponse, RecoveryPathExhausted
from .faults import StateConflict
from .recovery import FailureRecord, RecoveryDecision
from .util import digest
from .workspace import tree_hash


class ProposalRecovery:
    def __init__(self, engine):
        self.engine = engine

    async def correct_candidate(self, spec, context, schema, ref, invalid):
        """Correct metadata against a sealed writer and retain any pre-existing authorization."""
        from pathlib import Path

        from .candidate_workspace import WorkspaceAccess
        from .providers import ProviderRouter
        from .recovery import RecoveryNeeded
        engine, store = self.engine, self.engine.store
        candidates = engine.authoring.candidates
        candidates.verify_seal(ref, ref.seal)
        operation = spec.operation + "/workspace/" + str(spec.generation)
        owner = "proposal/" + digest([spec.stage, operation])
        key = "proposal-recovery/candidate/" + digest([spec.operation, spec.generation])
        identity = digest([spec.model_dump(), context, ref.model_dump(), invalid])
        state = store.get(spec.run, key)
        if state is None:
            counter = "proposal-recovery/count/" + owner
            count = store.get(spec.run, counter, 0) + 1
            failure = FailureRecord.create(kind="proposal", component="provider_response", origin_id=owner,
                step="structured_response", phase=spec.stage, obligations=[digest(schema.model_json_schema())],
                evidence_refs=[key], evidence={"response_contract": {"stage": spec.stage, "operation": operation,
                    "schema": schema.__name__, "source_hash": tree_hash(Path(ref.source)), "failed_responses": count,
                    "candidate": ref.model_dump(), "unaccepted_response": invalid,
                    "action_effect": ("Complete unresolved metadata fields with read-only access to this sealed candidate."
                                      if isinstance(engine.agent, ProviderRouter) else
                                      "Correct metadata once with read-only access to the same sealed candidate; no file writes or checks.")}})
            state = {"version": 1, "identity": identity, "phase": "rejected",
                     "active": {"attempt": count, "failure": failure.model_dump()}}
            store.checkpoints(spec.run, {key: state, counter: count})
        if state.get("version") != 1 or state["identity"] != identity:
            raise StateConflict("Candidate metadata correction inputs changed; retain the original operation")
        if state["phase"] == "completed":
            if state.get("completion"):
                from .metadata_completion import replay
                return replay(engine, spec, schema, state)
            return schema.model_validate(engine.artifacts.json(state["result"]))
        failure = FailureRecord.model_validate(state["active"]["failure"])
        if state["phase"] == "exhausted":
            raise RecoveryNeeded(failure)
        if isinstance(engine.agent, ProviderRouter):
            from .metadata_completion import resume
            return await resume(engine, spec, context, schema, ref, invalid, key, state)
        if not state.get("permit"):
            suggested = RecoveryDecision(failure_id=failure.id, action="recheck", budget_owner=owner,
                evidence_refs=["failure.evidence.response_contract"], reason="Correct metadata once without reopening the author writer")
            _, permit = await engine.recovery_policy.authorize(spec.run, failure, state["active"], Path(ref.source),
                None, suggested, operation="candidate-metadata", candidates={"recheck": suggested}, force_decision=True,
                workspace_access=WorkspaceAccess(mode="read_only", purpose="decision", candidate=ref, input_seal=ref.seal))
            state.update(permit=permit, phase="authorized")
            store.checkpoint(spec.run, key, state)
        engine.recovery_policy.validate_consumption(spec.run, state["permit"], expected={"recheck"})
        engine.recovery_policy.start(spec.run, state["permit"])
        candidates.verify_seal(ref, ref.seal)
        request = {**context, "workspace_metadata_correction": {"candidate_seal": ref.seal,
            "original_invalid_response": invalid, "instruction": "Return only corrected metadata for these existing files. "
                "Preserve the original full task, source and contracts. No new editing or execution is authorized."}}
        try:
            result = await engine._invoke(spec.stage, request, schema, Path(ref.source), spec.run,
                operation + "/metadata-correction", fresh=True, interactive_retry=False,
                workspace_access=WorkspaceAccess(mode="read_only", purpose="metadata_correction", candidate=ref, input_seal=ref.seal))
        except InvalidStructuredResponse:
            candidates.verify_seal(ref, ref.seal)
            counter = "proposal-recovery/count/" + owner
            state.update(phase="exhausted", failed_correction=store.get(spec.run,
                "candidate-invalid-correction/" + digest(operation + "/metadata-correction")))
            store.checkpoints(spec.run, {key: state, counter: store.get(spec.run, counter, 0) + 1})
            engine.recovery_policy.complete(spec.run, state["permit"], {"status": "invalid_structured_response"})
            engine.recovery_policy.finish_cycle(spec.run, state["active"], {"status": "invalid_structured_response"})
            raise
        candidates.verify_seal(ref, ref.seal)
        outcome = {"status": "response_validated", "response_hash": digest(result.model_dump())}
        # Response is durable before permit consumption; a recording interruption
        # reconciles this same read-only operation, never redispatches its writer.
        engine.recovery_policy.complete(spec.run, state["permit"], outcome)
        engine.recovery_policy.finish_cycle(spec.run, state["active"], outcome)
        state.update(phase="completed", result=engine.artifacts.put(result.model_dump(), "recovered_candidate_metadata"))
        store.checkpoint(spec.run, key, state)
        return result

    async def invoke(self, stage, context, schema, work, rid, operation, fresh, *,
                     workspace_access=None, interactive_retry=True):
        from . import authority_completion, coverage_rereview
        from . import ordinary_coverage_recovery as coverage
        from . import plan_review_completion, prototype_review_completion
        from .delivery_review_correction import (
            authorization_publication,
            dispatch_scope,
            finish_attempt,
            start_publication,
        )
        from .research_review_operation import scope as research_review_scope
        from . import research_review_completion

        engine, store = self.engine, self.engine.store
        exceptional = await coverage_rereview.invoke(engine, rid, stage, operation, context, schema, work,
                                                      workspace_access)
        if exceptional is not None:
            return exceptional
        if workspace_access is not None and workspace_access.mode != "read_only":
            raise StateConflict("Proposal correction cannot reopen a candidate writer")
        source = tree_hash(work)
        owner = "proposal/" + digest([stage, research_review_scope(operation)])
        counter = "proposal-recovery/count/" + owner
        generation = store.run(rid)["data"].get("replans", 0)
        inputs = [stage, operation, context, schema.model_json_schema(), str(work), source, generation]
        if workspace_access is not None:
            inputs.append(workspace_access.model_dump())
        identity = digest(inputs)
        key = "proposal-recovery/requests/" + identity
        state = store.get(rid, key, {})
        if (not state and stage == "coverage_review" and fresh and workspace_access is not None
                and (context.get("controller_review_basis") or {}).get("intake_plan", {}).get("batched")):
            return await authority_completion.resume(engine, rid, stage, operation, context, schema, work,
                                                     workspace_access, None, key, {})
        if not state and plan_review_completion.applies(engine, rid, stage, operation, workspace_access, state, key):
            return await plan_review_completion.resume(engine, rid, operation, context, schema, work,
                                                       workspace_access, key, state)
        design_correction = coverage.design_review(engine, stage, operation, workspace_access)
        while True:
            if workspace_access is not None:
                ref = workspace_access.candidate
                if ref is None or str(work) != ref.source or workspace_access.input_seal != ref.seal:
                    raise StateConflict("Read-only proposal correction lost its exact candidate binding")
                engine.authoring.candidates.verify_seal(ref, ref.seal)
            if tree_hash(work) != source:
                raise StateConflict("Proposal recovery inputs changed; preserve the original request and user edits")
            if state.get("phase") == "completed":
                if state.get("completion"):
                    return authority_completion.replay(engine, rid, stage, operation, context, schema, work,
                                                        workspace_access, key, state)
                if design_correction:
                    return coverage.replay_design(engine, rid, operation, context, schema, work, workspace_access,
                                                  key, state)
                if (coverage.applies(engine, stage, operation, workspace_access, state)
                        or coverage.plan_review(engine, stage, operation, workspace_access, state)
                        or coverage.research_review(engine, stage, operation, workspace_access, state)
                        or coverage.prototype_review(engine, stage, operation, workspace_access, state)):
                    return await coverage.replay(engine, rid, stage, operation, context, schema, work,
                                                 workspace_access, key, state)
                return engine._validate_stage_response(schema.model_validate(engine.artifacts.json(state["result"])), stage, context, rid)
            if state.get("phase") == "rejected":
                supplement = authority_completion.marker(engine, rid, stage, operation, context, workspace_access, state, key)
                if supplement is not None:
                    return await authority_completion.resume(engine, rid, stage, operation, context, schema, work,
                                                             workspace_access, supplement, key, state)
                if not state.get("permit") and coverage.research_review(engine, stage, operation, workspace_access, state):
                    return await research_review_completion.resume(
                        engine, rid, operation, context, schema, work, workspace_access, key, state)
                if state.get("permit"):
                    outcome = {"status": "invalid_structured_response"}
                    if not finish_attempt(engine, rid, stage, operation, workspace_access, state, outcome):
                        engine.recovery_policy.complete(rid, state["permit"], outcome)
                        engine.recovery_policy.finish_cycle(rid, state["permit_active"], outcome)
                if plan_review_completion.applies(engine, rid, stage, operation, workspace_access, state, key):
                    return await plan_review_completion.resume(engine, rid, operation, context, schema, work,
                                                               workspace_access, key, state)
                if prototype_review_completion.applies(engine, stage, operation, workspace_access, state):
                    return await prototype_review_completion.resume(engine, rid, operation, context, schema, work,
                                                                    workspace_access, key, state)
                if state.get("authority_rejections", 0) >= 2:
                    raise RecoveryPathExhausted({owner: {"evidence": key}},
                        "The same frozen review authority request failed after its format correction. "
                        "Preserve both responses; diagnose the source/protocol instead of repeatedly regenerating a verdict.")
                failure = FailureRecord.model_validate(state["active"]["failure"])
                suggested = RecoveryDecision(failure_id=failure.id, action="recheck", budget_owner=owner,
                    evidence_refs=["failure.evidence.response_contract"],
                    reason="当前阶段响应未通过结构校验；评估是否按同一任务与 schema 重新生成提案，不执行源码修改或验收。")
                publication = authorization_publication(engine, rid, stage, operation, context, schema,
                    work, workspace_access, key, state)
                with (dispatch_scope(engine, rid, stage, operation, context, schema, work, workspace_access, key, state, 'decision'),
                      coverage.dispatch_scope(engine, rid, stage, operation, context, schema, work, workspace_access, key, state, "decision")):
                    _, permit = await engine.recovery_policy.authorize(rid, failure, state["active"], work, None, suggested,
                        operation="proposal-response", candidates={"recheck": suggested}, force_decision=True,
                        supersede_keys=state.get("legacy_question_keys", []),
                        **({"publication": publication} if publication is not None else {}),
                        **({"workspace_access": workspace_access.model_copy(update={"purpose": "decision"})}
                           if workspace_access is not None else {}))
                state.update(phase="authorized", permit=permit, permit_active=state["active"],
                             attempt=state["active"]["attempt"])
                store.checkpoint(rid, key, state)
            attempt = state.get("attempt", 0)
            request = context if not attempt else coverage.response_retry(
                engine, stage, operation, context, schema, workspace_access, state, attempt)
            call_key = operation if not attempt else f"{operation}/response-retry/{attempt}"
            result = (coverage.replay_design(engine, rid, operation, context, schema, work, workspace_access,
                                             key, state) if design_correction and attempt else None)
            if result is None:
                publication = start_publication(engine, rid, stage, operation, workspace_access, key, state)
                engine.recovery_policy.start(rid, state.get("permit"),
                    **({"publication": publication} if publication is not None else {}))
                if workspace_access is not None:
                    engine.authoring.candidates.verify_seal(workspace_access.candidate, workspace_access.input_seal)
            try:
                if result is None:
                    with (dispatch_scope(engine, rid, stage, operation, context, schema, work, workspace_access, key, state, 'retry'),
                          coverage.dispatch_scope(engine, rid, stage, operation, context, schema, work, workspace_access, key, state, "retry")):
                        result = await engine._invoke_once(stage, request, schema, work, rid, call_key, fresh,
                            logical_operation=operation, logical_context=context,
                            workspace_access=workspace_access, interactive_retry=interactive_retry)
            except InvalidStructuredResponse as exc:
                if tree_hash(work) != source:
                    raise StateConflict("Proposal source changed after an invalid response; preserve user edits") from None
                count = store.get(rid, counter, 0) + 1
                from .prototype_review import InvalidPrototypeReview, PrototypeReview
                from .prototype_review import valid_basis as valid_prototype_basis
                from .review_authority import InvalidAuthorityReview, valid_basis
                authority = exc.details if isinstance(exc, (InvalidPrototypeReview, InvalidAuthorityReview)) else None
                if authority is None and engine.authority.consumes(schema):
                    # Strict provider parsing can reject a review before its
                    # semantic authority validator runs. Count that response
                    # against the same frozen review's correction allowance;
                    # do not infer a specific missing field or product defect.
                    prototype = issubclass(schema, PrototypeReview)
                    basis = context.get("prototype_review_basis" if prototype else "controller_review_basis")
                    if (valid_prototype_basis if prototype else valid_basis)(basis):
                        authority = {"code": "invalid_structured_review_response",
                            "contract": "prototype_review_authority" if prototype else "review_authority",
                            "version": basis["version"], "basis_hash": basis["hash"]}
                if authority:
                    state["authority_validation"] = authority
                    state["authority_rejections"] = state.get("authority_rejections", 0) + 1
                    if (isinstance(exc, InvalidAuthorityReview)
                            and research_review_completion.retains_initial_response(authority["code"])
                            and coverage.research_review(engine, stage, operation, workspace_access, state)):
                        state["initial_review_response"] = engine.artifacts.put(
                            exc.response, "unaccepted_research_review")
                failure = FailureRecord.create(kind="proposal", component="provider_response", origin_id=owner,
                    step="structured_response", phase=stage, obligations=[digest(schema.model_json_schema())],
                    evidence_refs=[key], evidence={"response_contract": {
                        "stage": stage, "operation": operation, "schema": schema.__name__,
                        "source_hash": source, "failed_responses": count,
                        **({"authority_validation": authority} if authority else {}),
                        "action_effect": "Repeat this read-only model invocation; no checks or file writes are authorized."}})
                pending = [q["key"] for q in store.decision_questions(rid, ["provider/" + call_key])
                           if q["answer"] is None]
                state.update(phase="rejected", active={"attempt": count, "failure": failure.model_dump()},
                             legacy_question_keys=pending)
                store.checkpoints(rid, {key: state, counter: count})
                continue
            if state:
                outcome = {"status": "response_validated", "response_hash": digest(result.model_dump())}
                if not finish_attempt(engine, rid, stage, operation, workspace_access, state, outcome):
                    engine.recovery_policy.complete(rid, state["permit"], outcome)
                    engine.recovery_policy.finish_cycle(rid, state["permit_active"], outcome)
                state.update(phase="completed", result=engine.artifacts.put(result.model_dump(), "recovered_proposal"))
                store.checkpoint(rid, key, state)
            return result
