"""Production plan-continuation inspections preserve original accepted task work."""
import asyncio
from copy import deepcopy

import pytest
from test_check_production_reaudit import reaudit_case as production_case

from auto_agents_2.candidate_workspace import CandidateWorkspace
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.util import digest
from auto_agents_2.workspace import WorkspaceManager


@pytest.mark.parametrize("boundary", ["reservation", "merge_receipt", "created", "acceptance", "commit", "publication"])
async def test_plan_task_inspection_restarts_without_another_writer_or_round(tmp_path, monkeypatch, boundary):
    fired = False
    refs = []
    start = WorkflowEngine.start
    def target(service, ref):
        return service.record(ref)["spec"]["purpose"] == "task_plan_recheck"
    def cut():
        nonlocal fired
        fired = True
        raise asyncio.CancelledError("completed controlled plan task boundary")
    async def resume_once(engine, *args, **kwargs):
        try:
            return await start(engine, *args, **kwargs)
        except asyncio.CancelledError:
            if not fired:
                raise  # The original test's intentional pre-integration pause.
            return await start(engine)
    monkeypatch.setattr(WorkflowEngine, "start", resume_once)
    create = CandidateWorkspace.create
    def create_cut(service, spec, *args, **kwargs):
        ref = create(service, spec, *args, **kwargs)
        if spec.purpose == "task_plan_recheck":
            refs.append(ref)
            with pytest.raises(StateConflict, match="author lease"):
                service.begin_write(ref, attempt="must-not-issue")
            if boundary == "created" and not fired:
                cut()
        return ref
    monkeypatch.setattr(CandidateWorkspace, "create", create_cut)
    snapshot = WorkspaceManager.snapshot_candidate
    def snapshot_cut(manager, candidates, ref):
        with candidates.store.connect() as db:
            rows = candidates.store.checkpoint_rows_db(db, ref.run, prefix="candidate-plan-recheck/")
        if boundary == "reservation" and not fired and any(row.get("phase") == "reserved" for _, row in rows):
            cut()
        return snapshot(manager, candidates, ref)
    monkeypatch.setattr(WorkspaceManager, "snapshot_candidate", snapshot_cut)
    merge = WorkspaceManager.merge_candidate_trees
    def merge_cut(manager, candidates, ref, *args, **kwargs):
        value = merge(manager, candidates, ref, *args, **kwargs)
        with candidates.store.connect() as db:
            rows = candidates.store.checkpoint_rows_db(db, ref.run, prefix="candidate-plan-recheck/")
        if boundary == "merge_receipt" and not fired and any(row.get("phase") == "merging" for _, row in rows):
            cut()
        return value
    monkeypatch.setattr(WorkspaceManager, "merge_candidate_trees", merge_cut)
    accept = CandidateWorkspace.accept
    def accept_cut(service, ref, metadata):
        value = accept(service, ref, metadata)
        if boundary == "acceptance" and not fired and target(service, ref):
            cut()
        return value
    monkeypatch.setattr(CandidateWorkspace, "accept", accept_cut)
    commit = WorkspaceManager.accept_candidate
    def commit_cut(manager, service, ref, *args):
        value = commit(manager, service, ref, *args)
        if boundary == "commit" and not fired and target(service, ref):
            cut()
        return value
    monkeypatch.setattr(WorkspaceManager, "accept_candidate", commit_cut)
    complete = ReviewEvidence.complete
    def publish_cut(service, rid, key, checks, **kwargs):
        value = complete(service, rid, key, checks, **kwargs)
        saved = (kwargs.get("updates") or {}).get("develop/task/T1", {})
        if boundary == "publication" and not fired and saved.get("phase") == "accepted" and saved.get("plan_recheck"):
            cut()
        return value
    monkeypatch.setattr(ReviewEvidence, "complete", publish_cut)
    workflow, rid = await production_case(tmp_path, monkeypatch)
    assert fired and len(refs) == 1
    saved = workflow.store.get(rid, "develop/task/T1")
    assert saved["observation_id"][0] == "plan_task_recheck"
    observation = workflow.store.get(rid, "automation/observations/T1/" + digest(saved["observation_id"]))
    assert observation["token"] == saved["observation_id"]


async def test_completed_plan_inspection_replay_requires_exact_evidence_and_verified_outcome(tmp_path, monkeypatch):
    workflow, rid = await production_case(tmp_path, monkeypatch)
    plan = parse_plan(workflow.store.get(rid, "plan"))
    task = plan.tasks[0]
    key = "develop/task/" + task.id
    saved = workflow.store.get(rid, key)
    calls, rounds = list(workflow.agent.calls), workflow.store.get(rid, "rounds/T1")
    context = {"specification": workflow.store.get(rid, "clarify")}
    assert await workflow._task(rid, task, saved["base"], plan, context) == saved["commit"]
    for damage in ("commit", "checks", "review", "outcome"):
        changed = deepcopy(saved)
        if damage == "commit":
            changed["commit"] = "0" * 40
        elif damage == "checks":
            changed["checks"][0]["exit_code"] = 2
        elif damage == "review":
            changed["review"]["approved"] = False
        with monkeypatch.context() as patch:
            if damage == "outcome":
                # Simulate a contradictory retained read without rewriting the
                # immutable real completed permit or manufacturing authority.
                original_get = workflow.store.get
                permit_key = saved["recovery_permit"]
                permit = deepcopy(original_get(rid, permit_key))
                permit["outcome"]["tasks"][task.id]["status"] = "failed"
                def corrupted(run, name, default=None):
                    return deepcopy(permit) if run == rid and name == permit_key else original_get(run, name, default)
                patch.setattr(workflow.store, "get", corrupted)
            else:
                workflow.store.checkpoint(rid, key, changed)
            with pytest.raises(StateConflict, match="Completed plan task inspection"):
                await workflow._task(rid, task, saved["base"], plan, context)
        if damage != "outcome":
            assert workflow.store.get(rid, key) == changed
            workflow.store.checkpoint(rid, key, saved)
        assert workflow.agent.calls == calls and workflow.store.get(rid, "rounds/T1") == rounds
    assert workflow.store.get(rid, key) == saved


@pytest.mark.parametrize("slot", ["task_origins", "rounds/new-unrelated-owner", "provider_research"])
async def test_plan_inspection_publication_compares_complete_origin_budget_map(tmp_path, monkeypatch, slot):
    complete = ReviewEvidence.complete
    retained = {}
    async def blocked(engine, rid, boundary):
        retained["engine"] = engine
        raise boundary
    monkeypatch.setattr(WorkflowEngine, "_wait_prerequisite", blocked)
    def race(service, rid, key, checks, **kwargs):
        saved = (kwargs.get("updates") or {}).get("develop/task/T1", {})
        if saved.get("plan_recheck"):
            postimage = ({**service.store.get(rid, slot), "concurrent": "new-owner"}
                         if slot in {"task_origins", "provider_research"} else {"round": 19})
            retained.update(rid=rid, candidate=saved["candidate"], postimage=postimage,
                            rounds=service.store.get(rid, "rounds/T1"))
            service.store.checkpoint(rid, slot, postimage)
        return complete(service, rid, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, "complete", race)
    with pytest.raises(StateConflict, match="Review publication inputs" if slot == "provider_research" else "origins or cumulative budgets"):
        await production_case(tmp_path, monkeypatch)
    workflow, rid = retained["engine"], retained["rid"]
    assert workflow.store.get(rid, slot) == retained["postimage"]
    assert workflow.store.get(rid, "rounds/T1") == retained["rounds"]
    assert not workflow.store.get(rid, "develop/task/T1").get("commit")
    assert not workflow.store.get(rid, "delivery/receipt")
    assert sum(stage == "implement" for stage, _ in workflow.agent.calls) == 1


@pytest.mark.parametrize("damage", [None, "unknown_environment", "different_plan"])
async def test_plan_inspection_reconciles_only_completed_same_source_environment_derivation(tmp_path, monkeypatch, damage):

    from auto_agents_2.candidate_workspace import CandidateRef, current_execution

    environment, start = WorkflowEngine._candidate_environment, WorkflowEngine.start
    counts = {"generator": 0, "environment": 0, "checks": 0}
    retained = {}
    async def blocked(engine, rid, boundary):
        retained["engine"] = engine
        raise boundary
    monkeypatch.setattr(WorkflowEngine, "_wait_prerequisite", blocked)
    async def derive_then_complete(engine, ref, rid, plan, context, **kwargs):
        data = engine.authoring.candidates.record(ref)
        if data["spec"]["purpose"] == "task_plan_recheck" and not retained:
            # Controlled generator with real same-source derivation receipts;
            # this is not a live installer or native provider qualification.
            retained.update(engine=engine, rid=rid, input=ref)
            counts["generator"] += 1
            ref, receipt = engine.authoring.candidates.derive_text(ref, generator="fixture-environment-annotation",
                version="1", path="next-env.d.ts", text="// controlled environment declaration\n")
            retained.update(output=ref, derivation=receipt)
            await engine.authoring.review_protection(ref, context)
            ensure, checks = engine.environments.ensure_candidate, engine._checks
            async def observed_environment(binding, *args, **kw):
                if binding.candidate.id == ref.id:
                    counts["environment"] += 1
                return await ensure(binding, *args, **kw)
            async def observed_checks(*args, **kw):
                binding = current_execution()
                if binding and binding.candidate.id == ref.id:
                    counts["checks"] += 1
                return await checks(*args, **kw)
            monkeypatch.setattr(engine.environments, "ensure_candidate", observed_environment)
            monkeypatch.setattr(engine, "_checks", observed_checks)
            value = await environment(engine, ref, rid, plan, context, **kwargs)
            consumer = engine.store.get(rid, "develop/task/T1")
            assert consumer["candidate"] == retained["input"].model_dump()
            with engine.store.connect() as db:
                original_wire = engine.store.checkpoint_wire_bytes_db(db, rid, "develop/task/T1")
            from auto_agents_2.legacy_report_author import require_task_binding
            # Typed owner discovery must not weaken generic old-ref reads or
            # perform the environment consumer's publication on its behalf.
            with pytest.raises(StateConflict, match="Candidate identity changed"):
                engine.authoring.candidates.record(retained["input"])
            assert require_task_binding(engine, rid, consumer) is False
            with engine.store.connect() as db:
                assert engine.store.checkpoint_wire_bytes_db(db, rid, "develop/task/T1") == original_wire
            completion = engine.store.get(rid, "candidate-environment/" + ref.id)
            assert completion["status"] == "completed" and completion["final_seal"] == value[0].seal
            if damage == "unknown_environment":
                completion["status"] = "started"
            elif damage == "different_plan":
                completion["plan_hash"] = "0" * 64
            if damage:
                engine.store.checkpoint(rid, "candidate-environment/" + ref.id, completion)
            retained["calls"] = list(engine.agent.calls)
            raise asyncio.CancelledError("environment and derivation complete before consumer seal update")
        return await environment(engine, ref, rid, plan, context, **kwargs)
    monkeypatch.setattr(WorkflowEngine, "_candidate_environment", derive_then_complete)
    async def resume(engine, *args, **kwargs):
        try:
            return await start(engine, *args, **kwargs)
        except asyncio.CancelledError:
            if not retained:
                raise
            assert counts == {"generator": 1, "environment": 1, "checks": 0}
            return await start(engine)
    monkeypatch.setattr(WorkflowEngine, "start", resume)
    if damage:
        with pytest.raises(StateConflict, match="environment derivation"):
            await production_case(tmp_path, monkeypatch, generated_scope="next-env.d.ts")
        workflow, rid = retained["engine"], retained["rid"]
        assert workflow.agent.calls == retained["calls"]
        assert workflow.store.get(rid, "develop/task/T1")["candidate"] == retained["input"].model_dump()
        assert not workflow.store.get(rid, "delivery/receipt")
        assert counts == {"generator": 1, "environment": 1, "checks": 0}
    else:
        workflow, rid = await production_case(tmp_path, monkeypatch, generated_scope="next-env.d.ts")
        saved = workflow.store.get(rid, "develop/task/T1")
        ref = CandidateRef.model_validate(saved["candidate"])
        assert ref == retained["output"] and ref.source == retained["input"].source
        proof = saved["plan_recheck_environment"]
        assert proof["input"] == retained["input"].model_dump() and proof["output"] == ref.model_dump()
        assert workflow.artifacts.bytes(proof["previous_wire"])
        assert counts == {"generator": 1, "environment": 1, "checks": 1}
        assert not workflow.authoring.candidates.record(ref).get("writer")


@pytest.mark.parametrize("boundary", [None, "observation", "failure_publication", "cycle_race", "absent_cycle_race"])
@pytest.mark.parametrize("kind", ["checks", "review"])
async def test_plan_inspection_rejection_finishes_once_after_progress_interruption(tmp_path, monkeypatch, boundary, kind):
    import sys

    from authority_review_fixtures import authority_review
    from plan_proposal_fixtures import EvidencePlanPatch
    from test_check_production_reaudit import ReauditAgent

    from auto_agents_2 import plan_task_recheck
    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.convergence import Convergence
    from auto_agents_2.models import Command
    from auto_agents_2.recovery import RecoveryNeeded
    from auto_agents_2.recovery_controller import RecoveryController

    class ObservedFailure(BaseException):
        pass
    retained = {}
    respond, observe = ReauditAgent._respond, Convergence.observe
    submit, start, complete = RecoveryController.submit, WorkflowEngine.start, ReviewEvidence.complete
    async def blocked(engine, rid, error):
        raise error
    monkeypatch.setattr(WorkflowEngine, "_wait_prerequisite", blocked)
    async def reject(self, stage, context, schema, workspace, rid, operation, fresh=False):
        result = await respond(self, stage, context, schema, workspace, rid, operation, fresh)
        if kind == "checks" and schema is EvidencePlanPatch:
            retained.update(engine=self.direct_engine, rid=rid)
            task = parse_plan(context["plan"]).tasks[0].model_copy(deep=True)
            task.checks.append(Command(argv=[sys.executable, "-c", "raise AssertionError('controlled inspection failure')"]))
            result.upsert_tasks = [task]
        saved = self.direct_engine.store.get(rid, "develop/task/T1", {})
        if kind == "review" and context.get("review_kind") == "implementation" and saved.get("plan_recheck"):
            retained.update(engine=self.direct_engine, rid=rid)
            return authority_review(context, approved=False, summary="Independent fixture review rejects this exact inspected source")
        return result
    monkeypatch.setattr(ReauditAgent, "_respond", reject)
    def cut():
        engine, rid = retained["engine"], retained["rid"]
        retained.update(cut=True, calls=list(engine.agent.calls), rounds=engine.store.get(rid, "rounds/T1"),
                        candidate=engine.store.get(rid, "develop/task/T1")["candidate"])
        async def forbidden(*args, **kwargs):
            raise AssertionError("Completed failed inspection must not execute checks or environment again")
        monkeypatch.setattr(engine.verifier, "run", forbidden)
        monkeypatch.setattr(engine.environments, "ensure_candidate", forbidden)
        raise asyncio.CancelledError("atomic failure boundary completed before caller return")
    def progress_cut(service, *args, **kwargs):
        value = observe(service, *args, **kwargs)
        if boundary == "observation" and kwargs.get("receipt_context") and not retained.get("cut"):
            cut()
        return value
    monkeypatch.setattr(Convergence, "observe", progress_cut)
    guards = plan_task_recheck.publication_guards
    def absent_cycle(engine, rid, task, base, plan, saved, **kwargs):
        value = guards(engine, rid, task, base, plan, saved, **kwargs)
        progress_key = "automation/observations/T1/" + digest(saved.get("observation_id"))
        if (boundary == "absent_cycle_race" and engine.store.get(rid, progress_key, {}).get("context")
                and not retained.get("cycle_removed")):
            permit = engine.store.get(rid, saved["recovery_permit"])
            engine.store.checkpoint(rid, "recovery/cycles/" + permit["cycle_id"], None)
            retained["cycle_removed"] = True
        return value
    monkeypatch.setattr(plan_task_recheck, "publication_guards", absent_cycle)
    def publish_cut(service, *args, **kwargs):
        saved = (kwargs.get("updates") or {}).get("develop/task/T1", {})
        if boundary in {"cycle_race", "absent_cycle_race"} and saved.get("plan_recheck_failure"):
            rid = args[0]
            permit = service.store.get(rid, saved["recovery_permit"])
            cycle_key = "recovery/cycles/" + permit["cycle_id"]
            original = service.store.get(rid, cycle_key)
            assert kwargs["guards"][cycle_key] == original
            if boundary == "absent_cycle_race":
                assert original is None and cycle_key not in kwargs["updates"]
            else:
                assert kwargs["updates"][cycle_key]["outcomes"] != original.get("outcomes")
            postimage = {**(original or {}), "outcomes": {"concurrent_observation": "preserve newer cycle result"}}
            retained.update(cycle_key=cycle_key, cycle=postimage, permit=permit,
                rounds=service.store.get(rid, "rounds/T1"),
                progress=service.store.get(rid, "automation/observations/T1/" + digest(saved["observation_id"])))
            service.store.checkpoint(rid, cycle_key, postimage)
        value = complete(service, *args, **kwargs)
        if boundary == "failure_publication" and saved.get("plan_recheck_failure") and not retained.get("cut"):
            cut()
        return value
    monkeypatch.setattr(ReviewEvidence, "complete", publish_cut)
    def observe_failure(controller, rid, failure):
        if failure.kind == kind and controller.store.get(rid, "develop/task/T1", {}).get("plan_recheck"):
            retained["failure"] = failure
            raise ObservedFailure()
        return submit(controller, rid, failure)
    monkeypatch.setattr(RecoveryController, "submit", observe_failure)
    async def resume(engine, *args, **kwargs):
        try:
            return await start(engine, *args, **kwargs)
        except asyncio.CancelledError:
            if not retained.get("cut"):
                raise
            return await start(engine)
    monkeypatch.setattr(WorkflowEngine, "start", resume)
    if boundary in {"cycle_race", "absent_cycle_race"}:
        with pytest.raises(StateConflict, match="Review publication inputs"):
            await production_case(tmp_path, monkeypatch)
        workflow, rid = retained["engine"], retained["rid"]
        saved = workflow.store.get(rid, "develop/task/T1")
        assert saved["phase"] == "tested" and not saved.get("commit")
        assert workflow.store.get(rid, saved["recovery_permit"]) == retained["permit"]
        assert workflow.store.get(rid, retained["cycle_key"]) == retained["cycle"]
        assert workflow.store.get(rid, "rounds/T1") == retained["rounds"]
        assert workflow.store.get(rid, "automation/observations/T1/" + digest(saved["observation_id"])) == retained["progress"]
        assert sum(stage == "implement" for stage, _ in workflow.agent.calls) == 1
        assert not workflow.store.get(rid, "delivery/receipt")
        return
    with pytest.raises(ObservedFailure):
        await production_case(tmp_path, monkeypatch)
    workflow, rid = retained["engine"], retained["rid"]
    saved = workflow.store.get(rid, "develop/task/T1")
    assert saved["phase"] == "rejected" and not saved.get("commit")
    permit = workflow.store.get(rid, saved["recovery_permit"])
    assert permit["outcome"]["tasks"]["T1"] == {"status": "failed", "kind": kind,
        "evidence": "develop/task/T1", "observation": digest(retained["failure"].evidence)}
    calls, rounds = list(workflow.agent.calls), workflow.store.get(rid, "rounds/T1")
    assert rounds["round"] == 1 and sum(stage == "implement" for stage, _ in calls) == 1
    if boundary:
        assert calls == retained["calls"] and rounds == retained["rounds"] and saved["candidate"] == retained["candidate"]
    ref = CandidateRef.model_validate(saved["candidate"])
    assert not workflow.authoring.candidates.record(ref).get("acceptance")
    plan = parse_plan(workflow.store.get(rid, "plan"))
    with pytest.raises(RecoveryNeeded) as again:
        await workflow._task(rid, plan.tasks[0], saved["base"], plan, {"specification": workflow.store.get(rid, "clarify")})
    assert again.value.failure == retained["failure"]
    assert workflow.agent.calls == calls and workflow.store.get(rid, "rounds/T1") == rounds
    assert workflow.store.get(rid, saved["recovery_permit"]) == permit
    assert workflow.store.get(rid, "develop/task/T1") == saved


async def test_plan_inspection_cannot_reinterpret_retained_source_privacy(tmp_path, monkeypatch):
    from auto_agents_2 import plan_task_recheck

    original = plan_task_recheck.inputs
    retained = {}
    async def blocked(engine, rid, boundary):
        raise boundary
    monkeypatch.setattr(WorkflowEngine, "_wait_prerequisite", blocked)
    def changed(engine, rid, *args, **kwargs):
        config = engine.config.load()
        retained.update(engine=engine, rid=rid, calls=list(engine.agent.calls), origins=engine.store.task_origin_state(rid))
        monkeypatch.setattr(engine.config, "load", lambda: config.model_copy(update={
            "sensitive_paths": [*config.sensitive_paths, "new-private-fixture/**"]}))
        return original(engine, rid, *args, **kwargs)
    monkeypatch.setattr(plan_task_recheck, "inputs", changed)
    with pytest.raises(StateConflict, match="source privacy inputs changed"):
        await production_case(tmp_path, monkeypatch)
    engine, rid = retained["engine"], retained["rid"]
    assert engine.agent.calls == retained["calls"] and engine.store.task_origin_state(rid) == retained["origins"]
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix="candidate-plan-recheck/")
    assert not engine.store.get(rid, "delivery/receipt")


@pytest.mark.parametrize("drift", ["cycle", "implementation_state"])
async def test_plan_inspection_success_does_not_replace_new_cycle_or_reopen_state(tmp_path, monkeypatch, drift):
    from auto_agents_2 import plan_task_recheck

    retained = {}
    guards, complete = plan_task_recheck.publication_guards, ReviewEvidence.complete
    async def blocked(engine, rid, boundary):
        retained.update(engine=engine, rid=rid)
        raise boundary
    monkeypatch.setattr(WorkflowEngine, "_wait_prerequisite", blocked)
    def reopen(engine, rid, task, base, plan, saved, **kwargs):
        if drift == "implementation_state" and saved.get("review", {}).get("approved") and not kwargs:
            state = engine.store.get(rid, "task_state/" + task.id)
            retained["state"] = {**state, "implementation": "needs_repair"}
            engine.store.checkpoint(rid, "task_state/" + task.id, retained["state"])
        return guards(engine, rid, task, base, plan, saved, **kwargs)
    monkeypatch.setattr(plan_task_recheck, "publication_guards", reopen)
    def cycle_race(service, rid, key, checks, **kwargs):
        saved = (kwargs.get("updates") or {}).get("develop/task/T1", {})
        if drift == "cycle" and saved.get("plan_recheck") and saved.get("phase") == "accepted":
            permit = service.store.get(rid, saved["recovery_permit"])
            cycle_key = "recovery/cycles/" + permit["cycle_id"]
            original = service.store.get(rid, cycle_key)
            assert kwargs["guards"][cycle_key] == original
            retained.update(permit_key=saved["recovery_permit"], permit=permit, cycle_key=cycle_key,
                            cycle={**original, "outcomes": {"concurrent": "preserve newer result"}})
            service.store.checkpoint(rid, cycle_key, retained["cycle"])
        return complete(service, rid, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, "complete", cycle_race)
    with pytest.raises(StateConflict, match="Review publication inputs" if drift == "cycle" else "implementation state or revision"):
        await production_case(tmp_path, monkeypatch)
    engine, rid = retained["engine"], retained["rid"]
    assert not engine.store.get(rid, "develop/task/T1").get("commit")
    assert not engine.store.get(rid, "delivery/receipt")
    assert engine.store.get(rid, "rounds/T1")["round"] == 1
    assert sum(stage == "implement" for stage, _ in engine.agent.calls) == 1
    if drift == "cycle":
        assert engine.store.get(rid, retained["cycle_key"]) == retained["cycle"]
        assert engine.store.get(rid, retained["permit_key"]) == retained["permit"]
    else:
        assert engine.store.get(rid, "task_state/T1") == retained["state"]


async def test_plan_inspection_checks_and_independent_review_use_one_source_under_real_bwrap(tmp_path, monkeypatch):
    from test_check_production_reaudit import ReauditAgent

    from auto_agents_2.candidate_workspace import current_execution

    checks, reviewed = [], []
    execute, respond = WorkflowEngine._checks, ReauditAgent._respond
    async def same_source(engine, rid, commands, work, environment, *args, **kwargs):
        binding = current_execution()
        if binding and engine.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "task_plan_recheck":
            assert not engine.sandbox.test_unconfined
            assert str(work) == binding.candidate.source
            checks.append(binding.candidate.model_dump())
        return await execute(engine, rid, commands, work, environment, *args, **kwargs)
    async def inspect(self, stage, context, schema, work, rid, operation, fresh=False):
        binding = current_execution()
        if binding and context.get("review_kind") == "implementation" and self.direct_engine.authoring.candidates.record(
                binding.candidate)["spec"]["purpose"] == "task_plan_recheck":
            assert str(work) == binding.candidate.source
            reviewed.append(binding.candidate.model_dump())
        return await respond(self, stage, context, schema, work, rid, operation, fresh)
    monkeypatch.setattr(WorkflowEngine, "_checks", same_source)
    monkeypatch.setattr(ReauditAgent, "_respond", inspect)
    workflow, rid = await production_case(tmp_path, monkeypatch, confined=True)
    saved = workflow.store.get(rid, "develop/task/T1")
    assert checks == reviewed == [saved["candidate"]]
    assert saved["checks"][0]["exit_code"] == 0 and saved["checks"][0]["passed_test_ids"]
    assert workflow.store.get(rid, "rounds/T1")["round"] == 1
