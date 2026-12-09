"""Exercise real candidate, gate, issue comparison and reservation paths with deterministic reviewers."""

import pytest
from test_candidate_intake import publish, setup

from auto_agents_2 import clause_migration, repair_history
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeMetadata, ScopedIntakeMetadata
from auto_agents_2.recovery import FailureRecord, RecoveryDecision


async def intake(tmp_path, monkeypatch, *, legacy=False):
    engine, rid, work, context, agent = setup(tmp_path)
    if legacy:
        original = CandidateSpec.for_run
        def old_spec(*args, **kwargs):
            kwargs["contracts"].pop("acceptance_schedule", None)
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


async def test_repeated_nonprototype_failure_runs_readonly_diagnosis_before_new_permit(tmp_path, monkeypatch):
    engine, rid, work, spec = await intake(tmp_path, monkeypatch)
    policy = engine.recovery_policy
    calls = []
    async def reviewer(stage, context, schema, workspace, run, op, fresh=False, **kwargs):
        assert stage == "recovery_diagnosis" and schema is repair_history.RepairAssessment
        access = kwargs["access"]
        assert access.mode == "read_only"
        with engine.store.connect() as db:
            def get(k):
                return engine.store.checkpoint_get_db(db, rid, k)
            assert repair_history.ticket(engine.store, db, get, {}, stage, context, schema, run, op, access,
                                         get("workspace-candidate/" + access.candidate.id))
        calls.append(op)
        topic, old = next(iter(context["previous"].items()))
        return schema(comparison_hash=context["comparison_hash"], action="plan_patch", comparisons=[{
            "current_id": context["current"][topic][0]["id"], "previous_id": old["observations"][0]["id"],
            "relationship": "shared_cause", "cause": "both commands use the same missing producer",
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
    _, second = await attempt(2)
    assert second != first and len(calls) == 1
    assert (await attempt(2))[1] == second and len(calls) == 1
    method = engine.store.get(rid, "repair/method/" + second)
    assert method["comparisons"][0]["next_method"] == "declare producer"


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


async def test_paused_rejected_candidate_review_reuses_report_then_requests_human(tmp_path, monkeypatch):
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
