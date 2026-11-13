"""Actual final candidate stays the recovery and recheck source; fixtures are not native proofs."""
import asyncio
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_decisions import ApprovingAgent
from test_workflow import engine

from auto_agents_2.candidate_workspace import CandidateRef, current_execution, source_identity_scope
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import tree_hash


@pytest.mark.parametrize("damage", [None, "permit", "completed", "source", "answers", "environment",
                                   "after_acceptance", "after_publication", "review_refusal", "failure_after_commit",
                                   "failure_before_commit", "checks_refusal"])
async def test_final_review_failure_rechecks_original_candidate_after_exact_recovery_dispatch(tmp_path, monkeypatch, damage):
    calls, inspections = [], []
    class Agent(ApprovingAgent):
        async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access=None):
            if stage in {"readme", "verify", "recovery_diagnosis", "decision"}:
                calls.append((stage, str(workspace), access.model_dump() if access else None))
            return await super().invoke(stage, context, schema, workspace, rid, operation, fresh, access=access)

        async def _respond(self, stage, context, schema, workspace, rid, operation, fresh=False):
            if stage == "verify" and (len([row for row in calls if row[0] == "verify"]) == 1
                                      or damage in {"review_refusal", "failure_after_commit", "failure_before_commit"}):
                return authority_review(context, approved=False, summary="Controlled independent final review refusal")
            if stage == "recovery_diagnosis":
                return Diagnosis(action="recheck", reason="Independently reassess the retained final source without another author",
                                 evidence_refs=context["failure"]["evidence_refs"])
            result = await super()._respond(stage, context, schema, workspace, rid, operation, fresh)
            if stage == "plan" and damage == "checks_refusal":
                from auto_agents_2.models import Command
                result = result.model_copy(update={"final_checks": [*result.final_checks,
                    Command(argv=[sys.executable, "-c", "raise SystemExit(7)"])]})
            return result

    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, Agent())
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    preparations = []
    ensure = workflow.environments.ensure_candidate
    async def environment(binding, *args, **kwargs):
        if workflow.authoring.candidates.record(binding.candidate)["spec"]["stage"] == "readme":
            preparations.append(binding.candidate.id)
        return await ensure(binding, *args, **kwargs)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", environment)
    checks = workflow._checks
    async def inspect(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["stage"] == "readme":
            inspections.append(binding.candidate.model_dump())
        return await checks(*args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", inspect)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new author used JSON application"))
    resume = workflow.recovery.resume
    dispatched = []
    async def pause_after_dispatch(rid):
        await resume(rid)
        key = workflow.store.get(rid, "recovery/final-action")
        assert key
        permit = workflow.recovery_policy.validate_consumption(rid, key, expected={"recheck"})
        pending = workflow.store.get(rid, "candidate/readme")
        ref = CandidateRef.model_validate(pending["candidate"])
        data = workflow.authoring.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            assert permit["source_hash"] == tree_hash(Path(ref.source))
        assert permit["phase"] == "started" and not data.get("acceptance")
        dispatched.append((key, ref))
        raise asyncio.CancelledError("controlled interruption after final recheck dispatch")
    monkeypatch.setattr(workflow.recovery, "resume", pause_after_dispatch)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    assert len(dispatched) == 1 and len(preparations) == 1
    key, ref = dispatched[0]
    diagnostic = [row for row in calls if row[0] in {"decision", "recovery_diagnosis"}]
    assert diagnostic and all(row[1] == ref.source and row[2]["mode"] == "read_only" for row in diagnostic)
    assert [row[0] for row in calls].count("readme") == 1
    monkeypatch.setattr(workflow.recovery, "resume", resume)
    if damage in {"permit", "completed", "source", "answers", "environment"}:
        from auto_agents_2.candidate_final import CandidateFinal
        from auto_agents_2.errors import AA2Error
        from auto_agents_2.models import parse_intake, parse_plan
        rid = workflow.store.current()["id"]
        pending = workflow.store.get(rid, "candidate/readme")
        before_calls, before_inspections = list(calls), list(inspections)
        counters = workflow.store.get(rid, "automation/final-round")
        if damage in {"permit", "completed"}:
            value = workflow.store.get(rid, key)
            workflow.store.checkpoint(rid, key, {**value, **({"source_hash": "unrelated"} if damage == "permit" else {"phase": "completed"})})
        elif damage == "source":
            Path(ref.source, "operator.txt").write_text("preserve user source")
        elif damage == "answers":
            question = workflow.store.request(rid, "clarify/final-recheck/0", "New fixture requirement?", "fixture-answer")
            workflow.store.answer(question["id"], "Preserve another explicit requirement", question["artifact_hash"])
        else:
            env_key = "candidate-environment/" + ref.id
            value = workflow.store.get(rid, env_key)
            workflow.store.checkpoint(rid, env_key, {**value, "status": "started"})
        plan = parse_plan(workflow.store.get(rid, "plan"))
        intake = parse_intake(workflow.store.get(rid, "clarify"))
        with pytest.raises(AA2Error):
            await CandidateFinal(workflow).execute(rid, workflow.store.root / "worktrees" / rid / "integration",
                plan, dict(pending["request"]), intake, workflow.store.get(rid, "clarify"), False)
        assert calls == before_calls and inspections == before_inspections
        assert workflow.store.get(rid, "automation/final-round") == counters
        assert not workflow.store.get(rid, "readme") and not workflow.store.get(rid, "verify/candidate")
        assert len(preparations) == 1
        if damage == "source":
            assert Path(ref.source, "operator.txt").read_text() == "preserve user source"
        return
    if damage in {"review_refusal", "failure_after_commit", "failure_before_commit", "checks_refusal"}:
        from auto_agents_2 import candidate_final_recovery
        from auto_agents_2.candidate_final import CandidateFinal
        from auto_agents_2.errors import AA2Error
        from auto_agents_2.models import parse_intake, parse_plan
        from auto_agents_2.recovery import RecoveryNeeded
        from auto_agents_2.util import digest
        rid = ref.run
        pending = workflow.store.get(rid, "candidate/readme")
        retain = candidate_final_recovery.retain
        def interrupted(*args, **kwargs):
            retain(*args, **kwargs)
            raise asyncio.CancelledError("controlled interruption after failed result transaction")
        if damage == "failure_after_commit":
            monkeypatch.setattr(candidate_final_recovery, "retain", interrupted)
        put = workflow.store._put
        def rollback(db, run, slot, value):
            put(db, run, slot, value)
            if slot.startswith("candidate/final-recheck/") and value.get("phase") == "completed":
                raise asyncio.CancelledError("controlled rollback inside failed result transaction")
        if damage == "failure_before_commit":
            monkeypatch.setattr(workflow.store, "_put", rollback)
        plan = parse_plan(workflow.store.get(rid, "plan"))
        intake = parse_intake(workflow.store.get(rid, "clarify"))
        async def execute():
            return await CandidateFinal(workflow).execute(rid, workflow.store.root / "worktrees" / rid / "integration",
                plan, dict(pending["request"]), intake, workflow.store.get(rid, "clarify"), False)
        with pytest.raises(asyncio.CancelledError if damage in {"failure_after_commit", "failure_before_commit"} else RecoveryNeeded):
            await execute()
        monkeypatch.setattr(candidate_final_recovery, "retain", retain)
        monkeypatch.setattr(workflow.store, "_put", put)
        if damage == "failure_before_commit":
            assert workflow.store.get(rid, key)["phase"] == "started"
            assert workflow.store.get(rid, "candidate/final-recheck/" + digest(key))["phase"] == "checking"
            assert workflow.store.get(rid, "recovery/final-action") == key
            completed_calls, completed_inspections = list(calls), list(inspections)
            with pytest.raises(RecoveryNeeded):
                await execute()
            assert calls == completed_calls and inspections == completed_inspections
        permit = workflow.store.get(rid, key)
        reservation = workflow.store.get(rid, "candidate/final-recheck/" + digest(key))
        cycle = workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])
        assert reservation["phase"] == permit["phase"] == cycle["phase"] == "completed"
        assert reservation["outcome"] == permit["outcome"] == cycle["outcomes"]
        assert permit["outcome"]["status"] == "unpassed" and reservation["failure_receipt"]
        assert workflow.store.get(rid, "recovery/final-action") is None
        before = list(calls), list(inspections), workflow.store.get(rid, "automation/final-round")
        with pytest.raises(AA2Error, match="unused source/plan/failure permit"):
            await execute()
        assert before == (calls, inspections, workflow.store.get(rid, "automation/final-round"))
        assert not workflow.store.get(rid, "readme") and not workflow.store.get(rid, "verify/candidate")
        assert not workflow.authoring.candidates.record(ref).get("acceptance")
        if damage == "checks_refusal":
            assert any(check["exit_code"] == 7 for check in workflow.store.get(rid, "verify/checks"))
            assert not [row for row in calls if row[0] == "verify"]
        return
    if damage in {"after_acceptance", "after_publication"}:
        from auto_agents_2.review_evidence import ReviewEvidence
        accept, complete = workflow.authoring.candidates.accept, ReviewEvidence.complete
        def accepted(candidate, metadata):
            value = accept(candidate, metadata)
            if candidate.id == ref.id:
                raise asyncio.CancelledError("controlled interruption after acceptance")
            return value
        def published(service, run, consumer, checks, **kwargs):
            value = complete(service, run, consumer, checks, **kwargs)
            if (kwargs.get("updates") or {}).get("verify/candidate"):
                raise asyncio.CancelledError("controlled interruption after consumer publication")
            return value
        if damage == "after_acceptance":
            monkeypatch.setattr(workflow.authoring.candidates, "accept", accepted)
        else:
            monkeypatch.setattr(ReviewEvidence, "complete", published)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start()
        assert workflow.authoring.candidates.record(ref)["acceptance"]
        assert workflow.store.get(ref.run, key)["phase"] == ("started" if damage == "after_acceptance" else "completed")
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accept)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
    result = await workflow.start()
    assert result["status"] == "SUCCEEDED"
    assert len(preparations) == 1 and len(inspections) == 2
    assert all(row == ref.model_dump() for row in inspections)
    assert [row[0] for row in calls].count("readme") == 1
    assert [row[0] for row in calls].count("verify") == 2
    assert workflow.store.get(result["id"], key)["phase"] == "completed"
    from auto_agents_2.util import digest
    reservation = workflow.store.get(result["id"], "candidate/final-recheck/" + digest(key))
    assert reservation["phase"] == "completed" and reservation["outcome"]["status"] == "verified"
    assert workflow.store.get(result["id"], "recovery/final-action") is None
    assert workflow.store.get(result["id"], "rounds/T1")["round"] == 1
    assert not list((workflow.store.root / "processes").glob("*.json"))
