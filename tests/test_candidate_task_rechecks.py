"""A new inspection cannot borrow acceptance or dispatch another author."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_task import fixture

from auto_agents_2.candidate_workspace import CandidateRef, source_identity_scope
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryDecision
from auto_agents_2.review_evidence import ReviewEvidence


@pytest.mark.parametrize("fault", [None, "after_review", "publication_authority", "completed_permit", "source",
                                   "permit_source", "permit_plan", "completed_receipt", "completed_review",
                                   "publication_source", "publication_budget", "retained_old_commit"])
async def test_accepted_task_recheck_keeps_same_source_acceptance_and_author_count(tmp_path, monkeypatch, fault):
    engine, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    commit = await engine._task(rid, task, base, plan, {"specification": {}})
    executions = []
    run_checks = engine.verifier.run
    async def observed_checks(*args, **kwargs):
        executions.append(True)
        return await run_checks(*args, **kwargs)
    monkeypatch.setattr(engine.verifier, "run", observed_checks)
    key = "develop/task/" + task.id
    old = engine.store.get(rid, key)
    ref = CandidateRef.model_validate(old["candidate"])
    original = engine.authoring.candidates.record(ref)
    rounds = engine.store.get(rid, "rounds/" + task.id)
    failure = engine._task_failure(rid, task, old, kind="evidence", step="recheck", record_outcome=False,
                                  verification_error="Controlled explicit inspection request")
    invoke = agent.invoke
    async def scoped(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        assert stage != "implement", "An accepted-source inspection must never call another author"
        if stage == "decision":
            return DecisionResult(action="approve", selected_action="recheck", reason="Controlled inspection fixture",
                evidence_refs=["failure"], expected_result="Fresh independent evidence for the same source")
        assert workspace == Path(ref.source)
        return await invoke(stage, context, schema, workspace, run, operation, fresh, access=access)
    agent.invoke = scoped
    engine.recovery.submit(rid, failure)
    active = engine.store.get(rid, "recovery/active")
    decision = RecoveryDecision(failure_id=failure.id, action="recheck", task_ids=[task.id],
        budget_owner=task.id, reason="Inspect retained accepted bytes", evidence_refs=["failure"])
    with source_identity_scope(ref, original["spec"]["sensitive_paths"], original["placeholders"]):
        _, permit = await engine.recovery_policy.authorize(rid, failure, active, Path(ref.source), plan, decision,
            operation="fixture-accepted-task-recheck", force_decision=True, candidates={"recheck": decision})
    active.update(permit=permit, decision=decision.model_dump())
    engine.store.checkpoints(rid, engine.recovery_policy.dispatch_updates(rid, active, [task.id]))
    saved = {**old, "phase": "reverify", "recovery_permit": permit,
             "observation_id": ["recheck", failure.id, active["attempt"], task.id]}
    if fault != "retained_old_commit":
        saved.pop("commit")
    engine.store.checkpoint(rid, key, saved)
    if fault == "completed_permit":
        grant = engine.store.get(rid, permit)
        grant["outcome"]["tasks"][task.id] = {"status": "already completed"}
        engine.store.checkpoint(rid, permit, grant)
    if fault in {"permit_source", "permit_plan"}:
        grant = engine.store.get(rid, permit)
        grant["source_hash" if fault == "permit_source" else "plan_hash"] = "unrelated-input"
        engine.store.checkpoint(rid, permit, grant)
    if fault == "source":
        Path(ref.source, "operator.txt").write_text("Preserve operator source\n")
    complete = ReviewEvidence.complete
    def interrupted(self, run, consumer, checks, **kwargs):
        if kwargs.get("guards"):
            if fault == "after_review":
                raise asyncio.CancelledError()
            if fault == "publication_authority":
                engine.store.checkpoint(rid, "clarify", {"summary": "Concurrent authority update"})
            if fault == "publication_source":
                Path(ref.source, "operator.txt").write_text("Preserve publication-time user edit\n")
            if fault == "publication_budget":
                engine.store.checkpoint(rid, "rounds/" + task.id, {**rounds, "round": rounds["round"] + 1})
        return complete(self, run, consumer, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, "complete", interrupted)
    if fault in {"completed_permit", "source", "publication_authority", "permit_source", "permit_plan",
                 "publication_source", "publication_budget"}:
        with pytest.raises(StateConflict):
            await engine._task(rid, task, base, plan, {"specification": {}})
        assert not engine.store.get(rid, key).get("commit")
        expected_rounds = {**rounds, "round": rounds["round"] + 1} if fault == "publication_budget" else rounds
        assert engine.store.get(rid, "rounds/" + task.id) == expected_rounds
        assert engine.authoring.candidates.record(ref) == original
        assert prepared == [ref.source]
        return
    if fault == "after_review":
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, task, base, plan, {"specification": {}})
        calls = list(agent.calls)
        async def no_checks(*args, **kwargs):
            raise AssertionError("Completed recheck must not execute twice after publication interruption")
        monkeypatch.setattr(engine.verifier, "run", no_checks)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
    assert await engine._task(rid, task, base, plan, {"specification": {}}) == commit
    final = engine.store.get(rid, key)
    assert final["candidate"] == old["candidate"] and final["workspace"] == old["workspace"]
    assert final["checks"] and final["recheck_receipt"] and final["candidate_recheck"]
    assert engine.authoring.candidates.record(ref) == original
    assert sum(row[0] == "implement" for row in agent.calls) == 1
    assert prepared == [ref.source] and engine.store.get(rid, "rounds/" + task.id)["round"] == 1
    assert engine.store.get(rid, permit)["outcome"]["tasks"][task.id]["status"] == "verified"
    assert len(executions) == 1
    if fault == "after_review":
        assert agent.calls == calls
    if fault in {"completed_receipt", "completed_review"}:
        if fault == "completed_receipt":
            final["recheck_receipt"] = original["acceptance"]
        else:
            final["review"]["summary"] = "Unbound replacement review"
        engine.store.checkpoint(rid, key, final)
        with pytest.raises(StateConflict, match="recheck"):
            await engine._task(rid, task, base, plan, {"specification": {}})
    else:
        assert await engine._task(rid, task, base, plan, {"specification": {}}) == commit
    assert len(executions) == 1
