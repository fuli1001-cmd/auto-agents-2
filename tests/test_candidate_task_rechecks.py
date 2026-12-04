"""A new inspection cannot borrow acceptance or dispatch another author."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_task import fixture

from auto_agents_2.candidate_workspace import CandidateRef, source_identity_scope
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import ControllerContractError
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import Diagnosis, RecoveryDecision, RecoveryNeeded
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.util import digest


@pytest.mark.parametrize("path_repair", [False, True])
async def test_frozen_formal_failure_diagnoses_or_rechecks_after_verified_launcher_fix(tmp_path, monkeypatch, path_repair):
    from auto_agents_2 import verification_recovery
    from auto_agents_2.task_protection_diagnosis import owner

    workflow, run, base, task, plan, agent, _ = fixture(tmp_path, monkeypatch)
    store, key = workflow.store, "develop/task/" + task.id
    context = {"specification": {}}
    real_check, real_invoke = workflow.verifier._check, agent.invoke
    checks, calls = [], []

    async def failed_once(*args, **kwargs):
        result = await real_check(*args, **kwargs)
        checks.append(result)
        if len(checks) == 1:
            return result.model_copy(update={"exit_code": 1, "failure_reasons": ["process_failed"]})
        return result

    async def diagnose(stage, wire, schema, work, rid, operation, fresh=False, *, access):
        if stage != "recovery_diagnosis":
            return await real_invoke(stage, wire, schema, work, rid, operation, fresh, access=access)
        assert schema is Diagnosis and access.mode == "read_only" and access.candidate.source == str(work)
        get = lambda name: store.get(rid, name)
        if not calls:
            calls.append("stopped before provider dispatch")
            raise ControllerContractError("diagnosis_access_registration")
        candidates = workflow.authoring.candidates
        rows = {}
        permit, _, _ = owner(candidates, get, rows, wire, schema, operation, access, candidates.record(access.candidate))
        assert permit == get("recovery/active")["diagnosis_permit"]
        assert any(name.startswith("candidate-verification/") for name in rows)
        calls.append("completed read-only diagnosis")
        return Diagnosis(action="recheck", task_ids=[task.id], evidence_refs=["failure.evidence.checks"],
                         reason="Verify the existing checks on the same sealed source")

    monkeypatch.setattr(workflow.verifier, "_check", failed_once)
    monkeypatch.setattr(agent, "invoke", diagnose)
    with pytest.raises(RecoveryNeeded) as failure:
        await workflow._task(run, task, base, plan, context)
    before = store.get(run, key)
    workflow.recovery.submit(run, failure.value.failure)
    with pytest.raises(ControllerContractError):
        await workflow.recovery.resume(run)
    active = store.get(run, "recovery/active")
    old_permit = active["diagnosis_permit"]
    operation = f"recovery/diagnose/{failure.value.failure.id}/{active['diagnosis_round']}"
    frozen_key = "recovery/invocation-inputs/" + digest(["recovery_diagnosis", operation])
    frozen = store.get(run, frozen_key)
    assert frozen is not None and store.get(run, "invocation/" + operation) is None
    if path_repair:
        proof = {"version": 1, "verification": "fixture-observation", "checks": digest(before["checks"])}
        monkeypatch.setattr(verification_recovery, "launcher_path_repair", lambda *args: proof)
    await workflow.recovery.resume(run)
    assert store.get(run, frozen_key) == frozen
    assert store.get(run, old_permit)["outcome"]["status"] == ("superseded_before_dispatch" if path_repair else "validated")
    assert len(calls) == (1 if path_repair else 2)
    assert await workflow._task(run, task, base, plan, context)
    assert len(checks) == 2 and not store.pending(run)
    assert store.get(run, key)["candidate"] == before["candidate"]


@pytest.mark.parametrize("fault", [None, "source", "after_commit"])
async def test_unaccepted_recheck_finishes_the_first_acceptance(tmp_path, monkeypatch, fault):
    engine, run, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    store, key = engine.store, "develop/task/" + task.id
    context = {"specification": {}}
    check = engine.verifier._check
    calls = []

    async def observe(*args, **kwargs):
        result = await check(*args, **kwargs)
        calls.append(result)
        if len(calls) == 1:
            return result.model_copy(update={"exit_code": 1, "failure_reasons": ["test_report_missing"],
                "report_status": "missing", "tests": 0, "test_ids": [], "passed_test_ids": [], "report": {}})
        return result

    monkeypatch.setattr(engine.verifier, "_check", observe)
    with pytest.raises(RecoveryNeeded) as failure:
        await engine._task(run, task, base, plan, context)
    original = store.get(run, key)
    ref = CandidateRef.model_validate(original["candidate"])
    assert not engine.authoring.candidates.record(ref).get("acceptance")
    engine.recovery.submit(run, failure.value.failure)
    await engine.recovery.resume(run)
    dispatched = store.get(run, key)
    permit = dispatched["recovery_permit"]
    assert dispatched["phase"] == "reverify"
    if fault == "source":
        (Path(ref.source) / "part.py").write_text("preserve changed source")
        with pytest.raises(StateConflict):
            await engine._task(run, task, base, plan, context)
        assert len(calls) == 1 and store.get(run, key) == dispatched
        return
    if fault == "after_commit":
        def interrupt(*args, **kwargs):
            assert engine.authoring.candidates.record(ref)["status"] == "COMMITTED"
            raise asyncio.CancelledError

        with monkeypatch.context() as interrupted:
            interrupted.setattr(ReviewEvidence, "complete", interrupt)
            with pytest.raises(asyncio.CancelledError):
                await engine._task(run, task, base, plan, context)
        assert not store.get(run, key).get("commit")
    commit = await engine._task(run, task, base, plan, context)
    completed = store.get(run, key)
    assert completed["commit"] == commit and completed["candidate"] == ref.model_dump()
    assert completed["checks"][0]["tests"] == 1 and completed["review"]["approved"]
    assert store.get(run, permit)["outcome"]["tasks"][task.id]["status"] == "verified"
    assert sum(call[0] == "implement" for call in agent.calls) == 1 and prepared == [ref.source]
    history = store.get(run, completed["unfinished_recheck"]["dispatch"])
    assert history["previous_tasks"][key]["checks"] == original["checks"]
    assert await engine._task(run, task, base, plan, context) == commit
    assert len(calls) == 2 and not store.pending(run)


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
