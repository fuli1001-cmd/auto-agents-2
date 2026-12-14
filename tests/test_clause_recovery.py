"""Exercise real candidate, gate, issue comparison and reservation paths with deterministic reviewers."""

import pytest
from test_candidate_intake import publish, setup

from auto_agents_2 import clause_migration, repair_history
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeMetadata, ScopedIntakeMetadata
from auto_agents_2.recovery import FailureRecord, RecoveryDecision
from auto_agents_2.util import digest


async def intake(tmp_path, monkeypatch, *, legacy=False):
    engine, rid, work, context, agent = setup(tmp_path)
    if legacy:
        original = CandidateSpec.for_run
        def old_spec(*args, **kwargs):
            # A pre-schedule candidate predates the dependent review contracts too.
            for name in ("acceptance_schedule", "intake_evidence", "intake_crosscheck", "intake_plan"):
                kwargs["contracts"].pop(name, None)
            return original(*args, **kwargs)
        monkeypatch.setattr(CandidateSpec, "for_run", old_spec)
        invoke = agent.invoke
        async def old_author(stage, context, schema, *args, **kwargs):
            if stage == "clarify":
                assert schema is IntakeMetadata
                result = await invoke(stage, context, ScopedIntakeMetadata, *args, **kwargs)
                return IntakeMetadata.model_validate(result.model_dump(exclude={"acceptance_schedule"}))
            return await invoke(stage, context, schema, *args, **kwargs)
        monkeypatch.setattr(agent, "invoke", old_author)
    metadata = await engine._candidate_intake(rid, work, context)
    review = await engine._candidate_intake_review(rid, metadata, context, 0)
    publish(engine, rid, metadata, review)
    engine._handoff_intake(rid, work, metadata)
    return engine, rid, work, metadata.model_dump()


async def test_legacy_schedule_checks_independent_receipts_and_restarts(tmp_path, monkeypatch):
    engine, rid, _, spec = await intake(tmp_path, monkeypatch, legacy=True)
    assert "acceptance_schedule" not in spec
    clause = dict(requirement_id="R1", key="value", acceptance_index=0, behavior="show seven",
                  source_ref="specification", quote="value is seven", owner="develop", due="verify", evidence="execution")
    calls = []
    async def reviewer(stage, context, schema, work, run, operation, fresh=False, **kwargs):
        calls.append(operation)
        access = kwargs["access"]
        assert stage == "coverage_review" and access.mode == "read_only"
        with engine.store.connect() as db:
            def get(k):
                return engine.store.checkpoint_get_db(db, rid, k)
            data = get("workspace-candidate/" + access.candidate.id)
            assert clause_migration.ticket(engine.store, db, get, {}, stage, context, schema, run,
                                           operation, access, data)
        if schema is clause_migration.ScheduleProposal:
            return schema(clauses=[clause])
        assert context["proposal"]["clauses"] == [clause]
        return schema(proposal_hash=context["proposal_hash"], reviewed_requirements=["R1"],
                      complete=True, explicit_timing_preserved=True, evidence_sufficient=True, reason="source checked")
    monkeypatch.setattr(engine.agent, "invoke", reviewer)
    key = clause_migration.slot(spec)
    persist = engine.store.checkpoints
    def interrupted(run, updates, **kwargs):
        if key in updates:
            raise RuntimeError("interrupted before publication")
        return persist(run, updates, **kwargs)
    with monkeypatch.context() as crash:
        crash.setattr(engine.store, "checkpoints", interrupted)
        with pytest.raises(RuntimeError, match="interrupted before publication"):
            await clause_migration.ensure(engine, rid, spec)
    assert len(calls) == 2 and engine.store.get(rid, key) is None
    await clause_migration.ensure(engine, rid, spec)
    await clause_migration.ensure(engine, rid, spec)
    assert len(calls) == 2
    assert clause_migration.schedule(engine.store, rid, spec) == [clause]
    assert engine.store.get(rid, "clarify") == spec
    accepted = engine.store.get(rid, key)
    engine.store.checkpoint(rid, key, {**accepted, "clauses": []})
    with pytest.raises(StateConflict):
        clause_migration.schedule(engine.store, rid, spec)


async def test_managed_allocation_accepts_its_schema_and_recovers_one_clean_rejection(tmp_path, monkeypatch):
    from auto_agents_2.artifacts import ArtifactStore
    from auto_agents_2.errors import InvalidStructuredResponse
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.providers import ProviderRouter

    engine, rid, _, spec = await intake(tmp_path, monkeypatch, legacy=True)
    router = ProviderRouter(engine.config, engine.store, engine.sandbox)
    engine.agent = router
    store = engine.store
    slot = clause_migration.slot(spec)
    provider = engine.config.load().active_provider
    clause = dict(requirement_id="R1", key="value", acceptance_index=0, behavior="show seven",
                  source_ref="specification", quote="value is seven", owner="develop", due="verify", evidence="execution")
    calls = []
    with pytest.raises(InvalidStructuredResponse):
        router._validate_ordinary_review(rid, "coverage-review/0", ReviewResult(approved=True, summary="fixture"),
                                         {}, engine.artifacts)

    async def provider_call(stage, context, schema, workspace, run, operation, *, workspace_access, **kwargs):
        calls.append(operation)
        with store.connect() as db:
            def get(k):
                return store.checkpoint_get_db(db, run, k)
            data = get("workspace-candidate/" + workspace_access.candidate.id)
            assert clause_migration.ticket(store, db, get, {}, stage, context, schema, run, operation, workspace_access,
                                           data, provider=provider)
        if operation == slot + "/propose":
            attempt = "attempt_fixture"
            owner = store.get(run, slot + "/owner")
            process = str(store.root / "processes" / "process_fixture.json")
            facts = dict(version=1, run_id=run, attempt=attempt, stage=stage, operation=operation,
                provider=provider, input_identity="input", category="controller_rejected",
                authority="provider_failure_observation", returncode=0, decoder_finished=True,
                decoder_error_present=False, projection_complete=True, result_seen=True,
                terminal_failure_count=0, error_count=0, tool_error_count=0,
                phase="structured_response", error_sources=["controller.structured_response"])
            ref = engine.artifacts.put(facts, "provider_failure")
            store.checkpoints(run, {
                "infra/" + operation + "/" + provider: dict(kind="ordinary_shared_provider", attempt=attempt, pending=True,
                    run=run, stage=stage, operation=operation, provider=provider, role="read_only", status="reserved",
                    process_record=process, logical_attempt=digest([operation, owner])),
                "provider-cleanup/" + attempt: dict(run=run, attempt=attempt, stage=stage, operation=operation,
                    provider=provider, status="cleaned", outcome="error", supervisor=process, input_identity="input",
                    process_start="1", command_pid=1, supervisor_pid=2),
                "provider-failure/" + attempt: ref})
            store.record_fault(run, dict(route="human", reason_code=InvalidStructuredResponse.code, phase=stage,
                                         human_requirement={"evidence": {"provider_failures": [ref]}}))
            def get(key):
                return store.get(run, key)
            assert clause_migration.response_failure(store, run, get, operation, provider, owner)
            for unavailable in ({"tool_error_count": 1}, {"projection_complete": False}, {"returncode": 1}):
                denied = engine.artifacts.put({**facts, **unavailable, "phase": "response_schema_validation",
                                              "error_sources": ["controller.response_schema_validation"]}, "provider_failure")
                store.checkpoint(run, "provider-failure/" + attempt, denied)
                assert clause_migration.response_failure(store, run, get, operation, provider, owner) is None
            store.checkpoint(run, "provider-failure/" + attempt, ref)
            raise InvalidStructuredResponse("fixture prior rejection", evidence={"provider_failures": [ref]})
        if schema is clause_migration.ScheduleProposal:
            assert operation.endswith("/correct-response") and context["response_correction"]
            result = schema(clauses=[clause])
        else:
            assert operation == slot + "/check" and context["proposal"] == {"clauses": [clause]}
            result = schema(proposal_hash=context["proposal_hash"], reviewed_requirements=["R1"],
                complete=True, explicit_timing_preserved=True, evidence_sufficient=True, reason="evidence checked")
        router._validate_ordinary_review(run, operation, result, context, engine.artifacts)
        raw = result.model_dump()
        store.checkpoint(run, "invocation/" + operation, {"result": raw,
            "artifact": ArtifactStore.reference(raw, stage), "candidate_seal": workspace_access.candidate.seal})
        return result

    monkeypatch.setattr(engine, "_invoke", provider_call)
    await clause_migration.ensure(engine, rid, spec)
    assert calls == [slot + "/propose", slot + "/propose/correct-response", slot + "/check"]
    await clause_migration.ensure(engine, rid, spec)
    assert len(calls) == 3 and clause_migration.schedule(store, rid, spec) == [clause]
    assert store.get(rid, "invocation/" + slot + "/propose") is None


@pytest.mark.parametrize("interruption", [None, "crash", "race"])
async def test_repeated_nonprototype_failure_runs_readonly_diagnosis_before_new_permit(tmp_path, monkeypatch, interruption):
    engine, rid, work, spec = await intake(tmp_path, monkeypatch)
    policy = engine.recovery_policy
    calls = []
    async def reviewer(stage, context, schema, workspace, run, op, fresh=False, **kwargs):
        assert stage == "recovery_diagnosis" and schema is repair_history.MethodAssessment
        access = kwargs["access"]
        assert access.mode == "read_only"
        with engine.store.connect() as db:
            def get(k):
                return engine.store.checkpoint_get_db(db, rid, k)
            assert repair_history.ticket(engine.store, db, get, {}, stage, context, schema, run, op, access,
                                         get("workspace-candidate/" + access.candidate.id))
        calls.append(op)
        topic, old = next(iter(context["previous"].items()))
        return schema(comparison_hash=context["comparison_hash"], action="plan_patch", prerequisite="in_scope", comparisons=[{
            "current_id": context["current"][topic][0]["id"], "previous_id": old["observations"][0]["id"],
            "relationship": "shared_cause", "cause": "both commands use the same missing producer",
            "strategy": "change_data_flow", "change_supported": True,
            "target": "check/build", "previous_strategy": "change_rule", "previous_target": "check/build",
            "current_fact": "missing output", "previous_fact": "missing output",
            "location": "build input", "previous_method": "rename output", "next_method": "declare producer",
            "original_case": "missing output", "sibling_case": "second target", "counterexample": "existing target",
            "expected": "both consumers see their declared output"}])
    monkeypatch.setattr(engine.agent, "invoke", reviewer)

    async def attempt(number):
        failure = FailureRecord.create(kind="checks", component="plan", origin_id="fixture", step="checks",
            obligations=["R1"], evidence_refs=["checks"], evidence={"checks": [{
                "command_hash": "build", "exit_code": 1, "source_hash": str(number),
                "test_ids": ["missing producer"], "passed_test_ids": [], "failure_reasons": ["missing output"]}]})
        suggested = RecoveryDecision(failure_id=failure.id, action="plan_patch", budget_owner="fixture",
                                     reason="Rephrase " + str(number), evidence_refs=["checks"])
        return await policy.authorize(rid, failure, {"attempt": number}, work, None, suggested,
                                      operation="fixture", established=True, candidates={"plan_patch": suggested},
                                      controller_owned=True)
    _, first = await attempt(1)
    assert not calls
    policy.start(rid, first)
    policy.complete(rid, first, {"status": "fixture_completed"})
    if interruption:
        apply = engine.store.apply_decision
        def interrupt(run, receipt, request, result, actor, guards, updates, *args, **kwargs):
            trial, = [key for key in updates if key.startswith("repair/trial/")]
            if interruption == "crash":
                raise RuntimeError("before authorization")
            engine.store.checkpoint(run, trial, "another-permit")
            outcome = apply(run, receipt, request, result, actor, guards, updates, *args, **kwargs)
            assert not outcome and engine.store.get(run, updates[trial]) is None
            return outcome
        with monkeypatch.context() as patch:
            patch.setattr(engine.store, "apply_decision", interrupt)
            with pytest.raises(RuntimeError if interruption == "crash" else StateConflict):
                await attempt(2)
        assert len(calls) == 1
        if interruption == "race":
            return
    _, second = await attempt(2)
    assert second != first and len(calls) == 1
    assert (await attempt(2))[1] == second and len(calls) == 1
    method = engine.store.get(rid, "repair/method/" + second)
    assert method["comparisons"][0]["next_method"] == "declare producer"
    assert engine.store.get(rid, second)["method_trial"]["method"] == digest(method)
    policy.start(rid, second)
    policy.complete(rid, second, {"status": "fixture_completed"})
    async def pause(question):
        assert "同一问题已按这套办法试过一轮" in question["prompt"] or "现有检查记录无法支持" in question["prompt"]
        return "n"
    engine.question_handler = pause
    import asyncio
    with pytest.raises(asyncio.CancelledError):
        await attempt(3)


def test_shared_clause_distinct_causes_and_no_evidence_are_not_automatic_retries():
    request = {"previous": {"clause": {"observations": [{"id": "old"}]}},
               "current": {"clause": [{"id": "a"}, {"id": "b"}]}, "comparison_hash": "fixture",
               "allowed_actions": ["repair"]}
    facts = dict(previous_id="old", cause="specific mechanism", location="component", previous_method="old",
                 next_method="new", original_case="case", sibling_case="variant", counterexample="other", expected="result")
    result = repair_history.RepairAssessment(comparison_hash="fixture", action="repair", comparisons=[
        dict(facts, current_id="a", relationship="shared_cause"), dict(facts, current_id="b", relationship="distinct_cause")])
    repair_history.validate(result, request)
    result.comparisons[0].next_method = "old"
    with pytest.raises(RecoveryPathExhausted):
        repair_history.validate(result, request)
    result.comparisons.pop()
    with pytest.raises(StateConflict):
        repair_history.validate(result, request)


@pytest.mark.parametrize("archive_again", [False, True])
async def test_paused_rejected_candidate_review_reuses_report_then_requests_human(tmp_path, monkeypatch, archive_again):
    from browser_fixtures import prototype_rows
    from prototype_review_fixtures import prototype_verdict
    from test_candidate_prototype import Author

    from auto_agents_2.engine import Replan
    from auto_agents_2.models import parse_intake
    from auto_agents_2.prototype_review import PrototypeFinding

    engine, rid, work, spec = await intake(tmp_path, monkeypatch, legacy=True)
    author = Author()
    author.engine = engine
    from auto_agents_2.workspace import git
    engine.store.invalidate(rid, ["plan"])
    engine.store.checkpoint(rid, "baseline", git(work, "rev-parse", "HEAD"))
    writer = author.invoke
    seen = []

    async def render(directory, output, actions):
        seen.append("browser")
        return prototype_rows(directory, actions, engine.artifacts)
    async def ensure(*args):
        pass
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", render)
    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    async def respond(stage, context, schema, workspace, run, op, fresh=False, *, access):
        if stage == "prototype":
            seen.append("write")
            return await writer(stage, context, schema, workspace, run, op, fresh, access=access)
        if schema is clause_migration.ScheduleProposal:
            return schema(clauses=[dict(key="result", requirement_id="R1", acceptance_index=0,
                behavior="use live behavior", source_ref="specification", quote="value is seven",
                owner="develop", due="verify", evidence="execution")])
        if schema is clause_migration.ScheduleAssessment:
            return schema(proposal_hash=context["proposal_hash"], reviewed_requirements=["R1"], complete=True,
                          explicit_timing_preserved=True, evidence_sufficient=True, reason="independently checked")
        assert stage == "review"
        seen.append(op)
        basis = context["prototype_review_basis"]
        if not context.get("controller_acceptance_schedule"):
            return prototype_verdict(context, approved=False, findings=[PrototypeFinding(
                severity="major", location="index.html", description="runtime behavior unavailable",
                evidence="read the actual UI", resolution="repair current prototype", criterion_id="requirement:0:R1",
                kind="defect", observation="semantic handling not implemented", evidence_refs=["candidate"],
                owner="prototype", requested_capability="none")])
        verdict = prototype_verdict(context)
        for row, criterion in zip(verdict.coverage, basis["criteria"], strict=True):
            if criterion.get("later"):
                row.status, row.evidence_refs = "later_stage", ["requirements"]
        return verdict
    engine.agent = author
    monkeypatch.setattr(author, "invoke", respond)

    async def prepare(defer=True):
        return await engine._prepare_prototype(rid, work, parse_intake(spec), spec,
            {"specification": spec}, "fixture", frozen_design_candidates=[], defer_human=defer)
    with pytest.raises(Replan) as first:
        await prepare()
    original = engine.store.get(rid, "prototype/pending")
    engine._controller_replan(rid, first.value)
    await engine._resume_replan(rid)
    history = engine.store.get(rid, "recovery/gate-history/0")
    assert history["checkpoints"]["prototype/pending"] == original
    await prepare()
    current = engine.store.get(rid, "prototype/pending")
    assert current["report"] == original["report"] and current["candidate"] == original["candidate"]
    assert current["review"]["approved"] and not original["review"]["approved"]
    assert seen.count("write") == seen.count("browser") == 1
    assert len([op for op in seen if "/reassess/" in op]) == 1
    await prepare()
    assert len([op for op in seen if "/reassess/" in op]) == 1
    assert engine.store.get(rid, "prototype_approval") is None
    assert engine.store.get(rid, "recovery/gate-history/0") == history
    if archive_again:
        engine._controller_replan(rid, Replan("clarify", "Clarify the requirements after prototype re-review"))
        await engine._resume_replan(rid)
        second_key = "recovery/gate-history/1"
        second = engine.store.get(rid, second_key)
        invocation_key = "invocation/prototype/workspace/1"
        assert second["checkpoints"]["prototype/pending"]["candidate"] == current["candidate"]
        assert invocation_key not in second["checkpoints"]
        assert engine.store.get(rid, invocation_key) is None

        marker = current["scope_reassessment"]
        receipt = engine.store.get(rid, marker)
        engine.store.checkpoint(rid, marker, {**receipt, "history_hash": "0" * 64})
        with pytest.raises(StateConflict, match="lost its original archive binding"):
            engine._prototype_reentry_context(rid, work, {})
        engine.store.checkpoint(rid, marker, receipt)

        context = engine._prototype_reentry_context(rid, work, {})["controller_prototype_reentry"]
        [prior] = context["candidates"]
        assert prior["checkpoint"] == second_key and prior["candidate"] == current["candidate"]
        assert prior["invocation"]["proposal"] == history["checkpoints"][invocation_key]["artifact"]
        assert engine.store.get(rid, "recovery/gate-history/0") == history
        assert engine.store.get(rid, second_key) == second
        assert engine.store.get(rid, "prototype_approval") is None
        return

    async def approve(question):
        assert question["key"] == "prototype-approval"
        seen.append("human")
        return "1"
    engine.question_handler = approve
    await prepare(defer=False)
    assert seen.count("human") == 1 and engine.store.get(rid, "prototype_approval")["human"]


async def test_research_reassesses_an_unchanged_report_after_gate_reset(tmp_path, monkeypatch):
    from authority_review_fixtures import authority_review
    from test_candidate_research import Researcher

    from auto_agents_2.document_reassessment import restore
    from auto_agents_2.engine import Replan
    from auto_agents_2.workspace import git

    engine, rid, work, spec = await intake(tmp_path, monkeypatch, legacy=True)
    engine.store.invalidate(rid, ["plan"])
    engine.store.checkpoint(rid, "baseline", git(work, "rev-parse", "HEAD"))
    researcher = Researcher(urls=())
    researcher.engine = engine
    original = researcher.invoke
    seen = []

    async def respond(stage, context, schema, path, run, op, fresh=False, *, access):
        seen.append(op)
        if stage == "provider_research":
            return await original(stage, context, schema, path, run, op, fresh, access=access)
        if schema is clause_migration.ScheduleProposal:
            return schema(clauses=[dict(key="value", requirement_id="R1", acceptance_index=0,
                behavior="value is seven", source_ref="specification", quote="value is seven",
                owner="develop", due="verify", evidence="execution")])
        if schema is clause_migration.ScheduleAssessment:
            return schema(proposal_hash=context["proposal_hash"], reviewed_requirements=["R1"], complete=True,
                          explicit_timing_preserved=True, evidence_sufficient=True, reason="source checked")
        if op == "research-review":
            return authority_review(context, approved=False, summary="expected a running application")
        assert "/reassess/" in op and access.mode == "read_only"
        return authority_review(context)
    engine.agent = researcher
    monkeypatch.setattr(researcher, "invoke", respond)
    ctx = {"specification": spec}
    with pytest.raises(Replan) as rejected:
        await engine._candidate_research(rid, work, ctx)
    engine._controller_replan(rid, rejected.value)
    await engine._resume_replan(rid)
    archived = engine.store.get(rid, "recovery/gate-history/0")["checkpoints"]["candidate/provider_research"]
    await clause_migration.ensure_at_boundary(engine, rid, spec, "provider_research")
    restore(engine, rid, "provider_research", work, ctx)
    recovered = engine.store.get(rid, "candidate/provider_research")
    assert recovered["candidate"] == archived["candidate"] and recovered["scope_reassessment"]
    await engine._candidate_research(rid, work, ctx)
    assert engine.store.get(rid, "provider_research")
    assert seen.count("provider_research/workspace/1") == 1 and len([op for op in seen if "/reassess/" in op]) == 1


@pytest.mark.parametrize("invalid", ["quote", "target", "permission", "user_choice", "external_state",
                                     "same_words", "reworded", "same_strategy", "missing_evidence",
                                     "same_archived_target", "wrong_observation"])
def test_method_qualification_requires_verifiable_in_scope_difference(invalid):
    from auto_agents_2.faults import HumanIntervention

    current = {"id": "c", "subject": "original assertion still fails"}
    old = {"id": "p", "subject": "original assertion failed", "lineage": "issue"}
    context = {"current": {"topic": [current]}, "previous": {"topic": {"observations": [old]}},
               "comparison_hash": "bound", "allowed_actions": ["repair"],
               "method_targets": {"topic": {"check/1": "original test"}}}
    row = dict(current_id="c", previous_id="p", relationship="shared_cause", cause="wrong field", location="reader",
               previous_method="retry read", next_method="correct the field mapping", original_case="empty input",
               sibling_case="related field", counterexample="valid input", expected="both fields read correctly",
               target="check/1", current_fact=current["subject"], previous_fact=old["subject"],
               strategy="change_rule", previous_strategy="repeat_existing", previous_target="check/1", change_supported=True)
    prerequisite = {"permission": "more_permission", "external_state": "external_state_unknown",
                    "user_choice": "user_choice", "missing_evidence": "missing_evidence"}.get(invalid, "in_scope")
    if invalid in {"same_archived_target", "wrong_observation"}:
        current.update(clause="runtime", location="requirements.md:12，playback")
        context["method_targets"]["topic"] = {"criterion/runtime": "runtime check"}
        scope = "p" if invalid == "same_archived_target" else "different-finding"
        context["previous_method_targets"] = {scope: {"playback": "R1"}}
        row.update(target="criterion/runtime", previous_target="playback", previous_strategy="change_rule")
    if invalid == "quote":
        row["previous_fact"] = "not observed"
    elif invalid == "target":
        row["target"] = "undeclared command"
    elif invalid == "same_words":
        row["next_method"] = row["previous_method"]
    elif invalid == "reworded":
        row.update(next_method="try reading again", change_supported=False)
    elif invalid == "same_strategy":
        row.update(next_method="describe the same edit differently", previous_strategy="change_rule")
    proposal = repair_history.MethodAssessment(prerequisite=prerequisite, comparison_hash="bound",
                                               action="repair", comparisons=[row])
    with pytest.raises(HumanIntervention if prerequisite != "in_scope" else RecoveryPathExhausted):
        repair_history.validate(proposal, context)


@pytest.mark.parametrize("case", ["new_method", "no_method", "unbound_prior"])
async def test_source_dispute_after_ordinary_repair_reaches_bounded_diagnosis(tmp_path, monkeypatch, case):
    from authority_review_fixtures import authority_review

    from auto_agents_2.engine import Replan
    from auto_agents_2.models import ReviewResult

    engine, rid, work, _ = await intake(tmp_path, monkeypatch)
    store = engine.store
    store.checkpoints(rid, {"plan": None, "recovery/active": None})

    def verdict(number):
        draft = {"document": f"Proposed source version {number}"}
        context, _ = engine.authority.prepare(rid, "review", {"review_kind": "research", "research": draft},
            ReviewResult, work, f"fixture-research/{number}")
        basis = context["controller_review_basis"]
        review = authority_review(context, approved=False, summary=f"Rejection {number}")
        review.authority["findings"][0].update(
            kind="source_dispute", owner="provider_research", criterion_id="stage:research",
            method_source="candidate", method_quote=draft["document"])
        for row in review.authority["coverage"]:
            cid = row["criterion_id"]
            criterion = next(c for c in basis["criteria"] if c["id"] == cid)
            row["status"] = ("unverified" if cid == "stage:research" else
                             "later_stage" if criterion.get("later") else "satisfied")
        engine.authority.record(rid, review, context, f"fixture-research/{number}")
        return review

    for n in (1, 2):
        with pytest.raises(Replan):
            engine.authority.route_dispute(rid, verdict(n))
    existing = store.get(rid, "authority/correction")
    ledger = "authority/no-progress/" + existing["lineage"]
    old_attempts = store.get(rid, ledger)

    # The last completed return used the usual failed-review path. Its reason
    # is not the reason recorded by the historical source-correction ledger.
    rejected = verdict(3)
    engine._controller_replan(rid, Replan("provider_research", "Ordinary review rejection",
                                         repair_review=digest(rejected.model_dump())))
    await engine._resume_replan(rid)
    prior = store.get(rid, "recovery/gate-history/0")["pending"]
    assert prior["reason"] != existing["reason"] and prior["granted"]

    review = verdict(4)
    if case == "unbound_prior":
        history = store.get(rid, "recovery/gate-history/0")
        store.checkpoint(rid, "recovery/gate-history/0",
                         {**history, "pending": {**prior, "evaluation": prior["evaluation"] + 1}})
        with pytest.raises(RecoveryPathExhausted):
            engine.authority.route_dispute(rid, review)
        assert store.get(rid, "replanning/pending") is None and store.get(rid, ledger) == old_attempts
        return

    with pytest.raises(Replan):
        engine.authority.route_dispute(rid, review)
    # The correction and diagnosis request survive even if interrupted before
    # the caller can handle Replan.
    pending = store.get(rid, "replanning/pending")
    assert pending["repair_review"] == digest(review.model_dump()) and not pending["granted"]
    assert store.get(rid, ledger)[:-1] == old_attempts
    calls = []

    async def diagnose(stage, ctx, schema, work, run, operation, fresh=False, *, access):
        assert stage == "recovery_diagnosis" and access.mode == "read_only"
        calls.append(operation)
        topic, history = next(iter(ctx["previous"].items()))
        current = ctx["current"][topic][0]
        old = history["observations"][0]
        target = next(iter(ctx["method_targets"][topic]))
        return schema(comparison_hash=ctx["comparison_hash"], action="provider_research", prerequisite="in_scope",
            comparisons=[dict(current_id=current["id"], previous_id=old["id"], relationship="shared_cause",
                cause="incorrectly scoped source", location=current["location"],
                previous_method="cite by title", next_method="map the response to the applicable source field",
                original_case="current reference", sibling_case="neighboring route", counterexample="unsupported route",
                expected="independent review confirms correct route", current_fact=current["observation"],
                previous_fact=old["observation"], strategy="change_verification", previous_strategy="repeat_existing",
                target=target, previous_target=target, change_supported=case == "new_method")])

    monkeypatch.setattr(engine.agent, "invoke", diagnose)
    if case == "no_method":
        with pytest.raises(RecoveryPathExhausted, match="无法支持"):
            await engine._grant_replan(rid, pending)
        assert not store.get(rid, "replanning/pending")["granted"]
    else:
        granted = await engine._grant_replan(rid, pending)
        permit = store.get(rid, granted["permit"])
        assert permit["actor"] == "rule" and permit["method_trial"]
        assert (await engine._grant_replan(rid, granted))["permit"] == granted["permit"]
    assert len(calls) == 1


def test_previous_intake_targets_bind_each_finding_to_its_parent_schedule():
    from types import SimpleNamespace

    parent = {"seal": {"hash": "parent"}}
    schedule = [{"key": key, "requirement_id": "R1"} for key in ("card", "card-controls", "inline-estimate")]
    draft = {"document_refs": [{"seal": parent["seal"]}], "acceptance_schedule": schedule}
    findings = [{"location": "requirements.md:15，card-controls"}, {"location": "assessment.acceptance_schedule.inline-estimate；requirements.md:24"}]
    review = {"approved": False, "findings": findings}
    key = digest(review)
    proof = {"basis": {"scope": "coverage_review"}, "review": review, "review_hash": key, "owned_candidate": draft}
    engine = SimpleNamespace(store=SimpleNamespace(get=lambda rid, name: proof),
                             authority=SimpleNamespace(receipt=lambda rid, raw: proof))
    observations = [{"id": digest([key, i]), "review": key, "location": finding["location"],
                     "candidate": digest({"assessment": draft})} for i, finding in enumerate(findings)]
    history = {"topic": {"candidate": parent, "observations": observations}}
    guards = {}
    assert repair_history.previous_intake_targets(engine, "run", {"parent": parent}, history, guards) == {
        observations[0]["id"]: {"card-controls": "R1"}, observations[1]["id"]: {"inline-estimate": "R1"}}
    assert guards == {"authority/reviews/" + key: proof}
    assert not repair_history.previous_intake_targets(engine, "run", {"parent": {"seal": "other"}}, history, {})
    observations[0]["location"] = "requirements.md:24，inline-estimate"
    with pytest.raises(StateConflict, match="location changed"):
        repair_history.previous_intake_targets(engine, "run", {"parent": parent}, history, {})


@pytest.mark.parametrize(("location", "quote", "expected"), [
    ("requirements.md:2", "Inspect export-duration and retry-budget", "export-duration"),
    ("requirements.md:3", "Inspect export-duration", None),
    ("requirements.md:2", "Inspect export-duration-legacy", None),
    ("other.md:2", "Inspect export-duration", None),
    ("requirements.md:4", "Inspect export-duration", None),
])
def test_bare_line_binds_only_the_cited_sealed_schedule_row(location, quote, expected):
    from types import SimpleNamespace

    ref = {"path": "requirements.md", "seal": "sealed-parent"}
    draft = {"document_refs": [ref]}
    def document_text(document):
        assert document == ref
        return "Heading\n| `export-duration` | Title |\n| `retry-budget` | Title |"
    authority = SimpleNamespace(document_text=document_text)
    keys = repair_history._cited_schedule_keys
    assert keys(authority, draft, ref["seal"], location, quote) == ({expected} if expected else set())
    assert not keys(authority, draft, "other-seal", location, quote)


@pytest.mark.parametrize("submitted", [True, False])
async def test_resume_rejected_intake_uses_exact_repair_question(tmp_path, monkeypatch, submitted):
    engine, rid, _, _, _ = setup(tmp_path)
    store = engine.store
    review = {"approved": False, "summary": "Check the controls"}
    parent = {"id": "prior"}
    pending = {"phase": "review_rejected", "metadata": {"requirements": [{"id": "R"}]},
               "candidate": {"id": "draft"}, "parent": parent, "review": review,
               "spec": {"contracts": {"acceptance_schedule": repair_history.VERSION}}}
    observed = {"topic": [{"id": "current", "subject": "missing assertion"}]}
    history = {"topic": {"candidate": parent, "observations": [
        {"id": "prior", "subject": "old assertion", "lineage": "initial"}]}}
    store.checkpoints(rid, {"candidate/clarify": pending, "repair/intake/topic": history["topic"]})
    monkeypatch.setattr(repair_history, "observations", lambda *args: observed)
    key = repair_history.intake_question_key(pending, review)
    binding = digest([key, observed, history])
    question = store.request(rid, key, "Supply evidence", binding)
    if submitted:
        store.answer(question["id"], "The measured duration is used for delivery", binding)
    async def diagnosis(*args):
        assert not submitted
        return repair_history.MethodAssessment(comparison_hash="bound", action="clarify",
            prerequisite="in_scope", comparisons=[repair_history.MethodComparison(
                current_id="current", previous_id="prior", relationship="shared_cause", cause="shared omission",
                location="requirement", previous_method="verify the draft", next_method="verify the running UI",
                original_case="first view", sibling_case="second view", counterexample="hidden control",
                expected="visible button", strategy="change_verification", previous_strategy="change_verification",
                target="criterion/current", previous_target="old-row", current_fact="missing assertion",
                previous_fact="old assertion", change_supported=True)])
    monkeypatch.setattr(repair_history, "diagnose", diagnosis)
    context = {}
    await repair_history.resume_intake_feedback(engine, rid, context)
    assert context["review_feedback"] == review
    assert store.get(rid, "clarify_context") == context
    assert not store.pending(rid)
    if submitted:
        assert store.submitted_answers(rid)[-1]["answer"] == context["additional_evidence"]
    else:
        assert store.question(question["id"])["superseded"]
    assert store.get(rid, "repair/intake/topic")["candidate"] == pending["candidate"]


@pytest.fixture
def intake_trials(tmp_path, monkeypatch):
    from types import SimpleNamespace

    engine, rid, _, _, _ = setup(tmp_path)
    criterion = "stage:acceptance-schedule"
    finding = {"finding_index": 0, "criterion_id": criterion, "owner": "clarify", "kind": "source_dispute"}
    basis = {"scope": "coverage_review"}
    topic = repair_history._review_topic("clarify", finding, basis)
    receipts = {}

    def draft(number, key, *, bound=True, location=None, extra=()):
        seal = {"hash": str(number)}
        metadata = {"document_refs": [{"seal": seal}],
                    "acceptance_schedule": [{"requirement_id": "R1", "key": key},
                                            *({"requirement_id": rid, "key": name} for rid, name in extra)]}
        if location is None:
            location = "assessment.acceptance_schedule." + key if bound else "Unspecified row"
        review = {"approved": False, "summary": str(number), "authority": {"findings": [finding]},
                  "findings": [{"location": location, "evidence": key}]}
        review_hash = digest(review)
        receipts[review_hash] = {"basis": basis, "owned_candidate": metadata, "review_hash": review_hash}
        return {"candidate": {"id": str(number), "seal": seal}, "metadata": metadata, "review": review}

    monkeypatch.setattr(engine.authority, "receipt", lambda rid, raw: receipts[digest(raw)])

    def trial(draft):
        obs = {"clause": criterion, "id": digest([digest(draft["review"]), 0])}
        observed = {topic: [obs]}
        result = SimpleNamespace(action="clarify", comparisons=[SimpleNamespace(current_id=obs["id"],
            target="criterion/" + criterion, strategy="change_verification")])
        return result, observed

    return engine, rid, topic, draft, trial


def test_intake_trials_distinguish_schedule_rows_under_one_criterion(intake_trials):
    engine, rid, topic, draft, trial = intake_trials
    store = engine.store
    previous = draft(1, "remaining-budget")
    result, observed = trial(previous)
    coarse, = repair_history.trial_keys(result, observed, {topic: {}})
    history = "candidate/clarify-history/" + digest(previous)
    owner = digest(previous["candidate"])
    store.checkpoints(rid, {history: previous, coarse: owner})
    for current in [draft(2, "remaining-budget"), draft(3, "new-row", bound=False)]:
        result, observed = trial(current)
        with pytest.raises(RecoveryPathExhausted):
            repair_history.intake_trial_updates(engine, rid, current, result, observed, {topic: {}}, {})

    current = draft(4, "cost-ledger")
    result, observed = trial(current)
    guards = {}
    updates = repair_history.intake_trial_updates(engine, rid, current, result, observed, {topic: {}}, guards)
    scoped, = updates
    assert scoped != coarse and guards[coarse] == owner and guards[history] == previous
    store.checkpoints(rid, updates)
    for later in [draft(5, "cost-ledger"), draft(6, "remaining-budget")]:
        result, observed = trial(later)
        with pytest.raises(RecoveryPathExhausted):
            repair_history.intake_trial_updates(engine, rid, later, result, observed, {topic: {}}, {})
    result, observed = trial(draft(7, "prototype-controls"))
    updates = repair_history.intake_trial_updates(engine, rid, draft(7, "prototype-controls"),
                                                  result, observed, {topic: {}}, {})
    assert len(updates) == 1 and coarse not in updates and scoped not in updates


def test_intake_trials_compare_every_named_row_and_keep_the_historical_owner(intake_trials):
    engine, rid, topic, draft, trial = intake_trials
    store = engine.store
    old = draft(1, "pagination", extra=[("R2", "cost-copy")],
                location="assessment.acceptance_schedule.pagination；acceptance_schedule.cost-copy")
    coarse, = repair_history.trial_keys(*trial(old), {topic: {}})
    history = "candidate/clarify-history/" + digest(old)
    owner = digest(old["candidate"])
    store.checkpoints(rid, {history: old, coarse: owner})

    def updates(candidate):
        return repair_history.intake_trial_updates(engine, rid, candidate, *trial(candidate), {topic: {}}, {})

    current = draft(2, "prototype-controls", extra=[("R1", "runtime-layout")],
                    location="FR-02[0]、prototype-controls、runtime-layout")
    scoped = updates(current)
    assert len(scoped) == 2 and coarse not in scoped
    store.checkpoints(rid, scoped)
    assert updates(current) == scoped
    assert store.get(rid, coarse) == owner
    for later in [
        draft(3, "prototype-controls", location="prototype-controls"),
        draft(4, "runtime-layout", location="acceptance_schedule.runtime-layout；规格第 325 行"),
        draft(5, "new", extra=[("R1", "runtime-layout")], location="runtime-layout、new"),
        draft(6, "new", extra=[("R2", "cost-copy")], location="new、cost-copy"),
        draft(7, "pagination", location="pagination"),
    ]:
        with pytest.raises(RecoveryPathExhausted):
            updates(later)
    for location in ("restart", "acceptance_schedule.restart；规格第 325 行", "requirements.md:325，restart",
                     "FR-01[2]、AC-02、restart", "FR-01、AC-02、restart"):
        assert len(updates(draft(8, "restart", location=location))) == 1


@pytest.mark.parametrize("location,extra", [
    ("ambiguous", [("R2", "ambiguous")]),
    ("ambiguous、new", [("R2", "ambiguous"), ("R1", "new")]),
    ("unknown、ambiguous", []),
    ("acceptance_schedule.unknown、ambiguous", []),
    ("acceptance_schedule.AC-02、ambiguous", []),
    ("ambiguous-extra", []),
    ("other.acceptance_schedule.ambiguous", []),
    ("docs/ambiguous.md:34", []),
    ("Check ambiguous separately", []),
])
def test_ambiguous_or_unverified_location_keeps_coarse_guard(intake_trials, location, extra):
    engine, rid, topic, draft, trial = intake_trials
    old = draft(1, "other")
    coarse, = repair_history.trial_keys(*trial(old), {topic: {}})
    engine.store.checkpoints(rid, {"candidate/clarify-history/" + digest(old): old, coarse: digest(old["candidate"])})
    current = draft(2, "ambiguous", location=location, extra=extra)
    with pytest.raises(RecoveryPathExhausted, match="无法把本轮审查意见对应到具体的验收排期"):
        repair_history.intake_trial_updates(engine, rid, current, *trial(current), {topic: {}}, {})


def test_schedule_can_own_an_acceptance_number():
    draft = {"acceptance_schedule": [{"key": "AC-02"}, {"key": "estimate"}]}
    assert repair_history._cited_schedule_keys(None, draft, None, "FR-01、AC-02、estimate", "") == {
        "AC-02", "estimate"}


@pytest.mark.parametrize("quoted_tail", [False, True])
def test_same_schedule_row_requires_distinct_frozen_obligations(tmp_path, monkeypatch, quoted_tail):
    engine, rid, _, _, _ = setup(tmp_path)
    store = engine.store
    receipts = {}
    monkeypatch.setattr(engine.authority, "receipt", lambda rid, raw: receipts[digest(raw)])
    first, second, third = "卡片无独立详情键", "横竖图等比留白", "详情展示故事"
    row = f"| AC-03 | {first}；{second}。{third}。 |"
    if quoted_tail:
        # A separate table header is also a substring of the first obligation.
        row = f"| AC-03 | {first}；保持原始比例，{second}。{third}。 |"
    text = f"| 卡片 | 类型 |\n{row}" if quoted_tail else row
    criteria = ["input:goals", "stage:acceptance-schedule"]

    def draft(number, missing, quoted, parent=None, *, source=text, behavior=None, dispute=None):
        seal = {"hash": str(number)}
        behavior = behavior or f"Check {quoted}"
        schedule = [dict(key="layout", requirement_id="FR-02", source_ref="input", quote=quoted, behavior=behavior)]
        metadata = {"document_refs": [{"seal": seal}], "acceptance_schedule": schedule}
        basis = {"scope": "coverage_review", "sources": {"input": {"kind": "submitted_input", "text": source}}}
        proofs = [dict(finding_index=0, criterion_id=criteria[0], owner="clarify", kind="defect", source_quote=row),
                  dict(finding_index=1, criterion_id=criteria[1], owner="clarify", kind="source_dispute",
                       method_quote=dispute or behavior)]
        review = {"approved": False, "summary": str(number), "authority": {
                  "basis_hash": digest(basis), "candidate_hash": digest(metadata), "findings": proofs},
                  "findings": [{"location": "FR-02[0]、AC-03、layout", "evidence": f"缺少「{missing}」"},
                               {"location": "layout", "evidence": f"缺少执行断言 {number}"}]}
        identity = digest(review)
        receipts[identity] = {"basis": basis, "owned_candidate": metadata, "review_hash": identity}
        return {"candidate": {"id": str(number), "seal": seal}, "metadata": metadata, "review": review,
                "parent": parent and parent["candidate"]}

    def compare(old, new):
        def facts(draft, index):
            review = draft["review"]
            proof = review["authority"]["findings"][index]
            topic = repair_history._review_topic("clarify", proof, {"scope": "coverage_review"})
            finding = review["findings"][index]
            return topic, dict(id=digest([digest(review), index]), review=digest(review), clause=criteria[index],
                               location=finding["location"], observation=finding["evidence"])

        current, previous, targets, archived, comparisons = {}, {}, {}, {}, []
        for i in range(2):
            topic, now = facts(new, i)
            _, before = facts(old, i)
            current[topic] = [now]
            previous[topic] = {"observations": [before]}
            target = "criterion/" + criteria[i]
            targets[topic] = {target: now["location"]}
            archived[before["id"]] = {"layout": "FR-02"}
            comparisons.append(repair_history.MethodComparison(
                current_id=now["id"], previous_id=before["id"], relationship="shared_cause",
                cause="Incomplete checks", location="layout", previous_method="old test", next_method="new test",
                original_case="card", sibling_case="detail", counterexample="stretch", expected="complete",
                strategy="change_verification", previous_strategy="change_verification", target=target,
                previous_target="layout", current_fact=now["observation"], previous_fact=before["observation"],
                change_supported=True))
        proposal = repair_history.MethodAssessment(prerequisite="in_scope", comparison_hash="bound",
                                                    action="clarify", comparisons=comparisons)
        request = dict(current=current, previous=previous, comparison_hash="bound", allowed_actions=["clarify"],
                       method_targets=targets, previous_method_targets=archived)
        guards = {}
        changed = repair_history._changed_obligations(engine, rid, new, guards)
        repair_history.validate(proposal, request, changed)
        return repair_history.intake_trial_updates(engine, rid, new, proposal, current, previous, guards, changed)

    a = draft(1, first, second)
    row_key = "repair/trial/" + digest([repair_history.METHOD_PROTOCOL, "acceptance_schedule", "clarify",
                                        "change_verification", ("FR-02", "layout")])
    owner = digest(a["candidate"])
    store.checkpoints(rid, {row_key: owner, "candidate/clarify-history/" + digest(a): a})
    ambiguous = draft(2, second, first, a, source=text + f"\n{second}。")
    assert not repair_history._schedule_obligations(engine, rid, ambiguous, {})
    for bad in [
        draft(2, first, first, a),  # same underlying issue, changed behavior and finding wording
        draft(2, "比例不对", first, a),  # paraphrase without a source citation
        draft(2, second + "、" + first, first, a),  # mixed old and new
        draft(2, second[1:], first, a),  # partial quote
        draft(2, f"{second}」和「{third}", first, a),  # two distinct citations
        draft(2, second, first, a, source=text + " changed"),
        draft(2, second, third, a),  # missing evidence for the earlier correction
        draft(2, second, first + " unverified suffix", a),
        draft(2, second, first, a, behavior=a["metadata"]["acceptance_schedule"][0]["behavior"]),
        draft(2, second, first, a, dispute="another row"),
        draft(2, second, first),  # unbound parent
    ]:
        with pytest.raises(RecoveryPathExhausted):
            compare(a, bad)
    b = draft(2, second, first, a)
    updates = compare(a, b)
    store.checkpoints(rid, {**updates, "candidate/clarify-history/" + digest(b): b})
    assert compare(a, b) == updates
    c = draft(3, third, second, b)
    store.checkpoints(rid, {**compare(b, c), "candidate/clarify-history/" + digest(c): c})
    for repeated in (first, second):
        with pytest.raises(RecoveryPathExhausted):
            compare(c, draft(4, repeated, third, c))
    if quoted_tail:
        with pytest.raises(RecoveryPathExhausted):
            compare(c, draft(4, f"保持原始比例，{second}", third, c))
    assert store.get(rid, row_key) == owner


def test_revision_sources_bind_repairs_to_sealed_schedule_rows(tmp_path, monkeypatch):
    from auto_agents_2.contract_reentry import catalogue, extend_basis
    from auto_agents_2.review_authority import source_text

    engine, rid, _, _, _ = setup(tmp_path)
    receipts = {}
    monkeypatch.setattr(engine.authority, "receipt", lambda rid, raw: receipts[digest(raw)])
    criteria = ["input:goals", "stage:acceptance-schedule"]
    text = "检查幅面。检查颜色。检查方向。"

    def draft(number, missing, fixed, parent=None, *, damage=None):
        seal = {"hash": str(number)}
        rows = [dict(key=key, requirement_id="FR-01", acceptance_index=2, source_ref="input",
                     quote=fixed, behavior=f"{key} 核对{fixed}") for key in ("output", "screen")]
        metadata = {"document_refs": [{"seal": seal, "path": "spec.md"}], "acceptance_schedule": rows}
        basis = {"scope": "coverage_review", "criteria": [],
                 "sources": {"input": {"kind": "submitted_input", "text": text}}}
        entries = catalogue("clarify", metadata)
        extend_basis(basis, dict(owner="clarify", previous={}, binding="binding", old={}, new=entries))
        findings = [dict(location="FR-01[2]、两条排期", evidence=f"缺少「{missing}」。候选文档第 1、2–3 行")]
        proofs = [dict(finding_index=0, criterion_id=criteria[0], owner="clarify", kind="defect",
                       source_quote=text)]
        for i, (ident, entry) in enumerate(entries.items(), 1):
            name = "revision:new:" + ident
            proofs.append(dict(finding_index=i, criterion_id=criteria[1] if i == 1 else name,
                               owner="clarify", kind="source_dispute", method_source=name,
                               method_quote=source_text(entry["value"])))
            findings.append(dict(location="输出检查", evidence="缺少执行断言"))
        if damage == "wrong_source":
            basis["sources"][proofs[1]["method_source"]]["value"] = rows[1]
        if damage == "partial":
            proofs[1]["method_quote"] = "核对"
        if damage == "conflict":
            findings[1]["location"] = "screen"
        if damage == "out_of_bounds":
            findings[0]["evidence"] = f"缺少「{missing}」。候选文档第 2–4 行"
        if damage == "wrong_slot":
            findings[0]["location"] = "FR-01[3]"
        review = dict(approved=False, summary=str(number), findings=findings,
                      authority={"findings": proofs, "basis_hash": digest(basis)})
        identity = digest(review)
        receipts[identity] = dict(review_hash=identity, basis=basis, review=review, owned_candidate=metadata)
        return dict(candidate={"id": str(number), "seal": seal}, metadata=metadata, review=review,
                    parent=parent and parent["candidate"])

    def sealed_text(ref):
        fixed = "检查方向" if ref["seal"]["hash"] == "1" else "检查幅面"
        return f"正文\n| `output` | FR-01[2] | output 核对{fixed} |\n| `screen` | FR-01[2] | screen 核对{fixed} |"

    monkeypatch.setattr(engine.authority, "document_text", sealed_text)
    previous = draft(1, "检查幅面", "检查方向")
    current = draft(2, "检查颜色", "检查幅面", previous)
    owner = digest(previous["candidate"])
    previous_hash = digest(previous["review"])
    engine.store.checkpoint(rid, "authority/reviews/" + previous_hash, receipts[previous_hash])
    engine.store.checkpoint(rid, "candidate/clarify-history/" + digest(previous), previous)
    guards = {}
    changed = repair_history._changed_obligations(engine, rid, current, guards)
    assert len(changed) == 2
    def fact(draft, index):
        item = draft["review"]["findings"][index]
        review_id = digest(draft["review"])
        return dict(id=digest([review_id, index]), review=review_id,
                    location=item["location"], observation=item["evidence"], clause=criteria[index],
                    candidate=digest({"assessment": draft["metadata"]}))

    observed, prior, targets, comparisons = {}, {}, {}, []
    for i, strategy in enumerate(("correct_interpretation", "change_verification")):
        old, new = fact(previous, i), fact(current, i)
        topic = repair_history._review_topic("clarify", current["review"]["authority"]["findings"][i],
                                             {"scope": "coverage_review"})
        observed[topic] = [new]
        prior[topic] = dict(observations=[old], candidate=previous["candidate"])
        target = "criterion/" + criteria[i]
        targets[topic] = {target: new["location"]}
        comparisons.append(repair_history.MethodComparison(
            current_id=new["id"], previous_id=old["id"], relationship="shared_cause",
            cause="gap", location="output", previous_method="check size", next_method="check color",
            original_case="size", sibling_case="color", counterexample="rotation", expected="both",
            strategy=strategy, previous_strategy=strategy, target=target, previous_target="output",
            current_fact=new["observation"], previous_fact=old["observation"], change_supported=True))
        trial = "repair/trial/" + digest([repair_history.METHOD_PROTOCOL, "acceptance_schedule",
                                          "clarify", strategy, ("FR-01", "output")])
        engine.store.checkpoint(rid, trial, owner)
    proposal = repair_history.MethodAssessment(prerequisite="in_scope", comparison_hash="bound",
                                               action="clarify", comparisons=comparisons)
    historical = repair_history.previous_intake_targets(engine, rid, current, prior, guards)
    assert historical[comparisons[0].previous_id] == {"output": "FR-01", "screen": "FR-01"}
    assert historical[comparisons[1].previous_id] == {"output": "FR-01"}
    request = dict(current=observed, previous=prior, comparison_hash="bound", allowed_actions=["clarify"],
                   method_targets=targets, previous_method_targets=historical,
                   current_schedule_keys={c.current_id: {"output"} for c in comparisons})
    with pytest.raises(RecoveryPathExhausted, match="尚未核实本轮新增的验收要求"):
        repair_history.validate(proposal, request, {})
    repair_history.validate(proposal, request, changed)
    updates = repair_history.intake_trial_updates(engine, rid, current, proposal, observed, prior, guards, changed)
    assert sum(value == owner for value in updates.values()) == 2
    sibling = "repair/trial/" + digest([repair_history.METHOD_PROTOCOL, "acceptance_schedule",
                                         "clarify", "correct_interpretation", ("FR-01", "screen")])
    assert updates[sibling] == digest(current["candidate"])
    engine.store.checkpoint(rid, sibling, owner)
    with pytest.raises(RecoveryPathExhausted, match="已经试过"):
        repair_history.intake_trial_updates(engine, rid, current, proposal, observed, prior, {}, changed)
    for damage in ("wrong_source", "partial", "conflict", "out_of_bounds", "wrong_slot"):
        invalid = draft(2, "检查颜色", "检查幅面", previous, damage=damage)
        assert not repair_history._changed_obligations(engine, rid, invalid, {})
