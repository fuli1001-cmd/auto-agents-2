"""Production joint final/task repair: exact source, original gates and restart counts."""
import asyncio
from pathlib import Path

import pytest
import test_final_task_repair_route as original
import test_workflow

from auto_agents_2 import final_task_repair
from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.sandbox import SandboxRunner


@pytest.mark.parametrize("fault", [None, "after_reservation", "after_author", "after_task_review",
                                   "after_acceptance", "after_commit", "after_git_before_receipt", "after_handoff",
                                   "before_publication", "after_publication", "after_checks", "after_check_batch",
                                   "after_review_response"])
async def test_joint_final_repair_uses_one_successor_and_does_not_repeat_completed_work(tmp_path, monkeypatch, fault):
    create = test_workflow.engine
    state, calls, checks = {}, [], []
    interrupted = False

    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        state["workflow"] = workflow
        state["agent"] = agent = workflow.agent
        invoke = agent.invoke
        async def recorded(stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
            calls.append((stage, str(workspace), context.get("review_kind"), access.model_dump() if access else None))
            if context.get("review_kind") == "implementation":
                assert "source_history" in context and "verification_observation" in context
                assert context["verification_observation"]["status"] == "valid_at_gate_entry"
            if stage == "verify":
                if agent.final_reviews == 0:
                    state["old_source"] = Path(workspace)
                    state["old_files"] = {name: (Path(workspace) / name).read_bytes() for name in ("README.md", "AGENTS.md", "calc.py")}
                else:
                    assert workflow.store.get(run_id, "task_state/T1")["evidence"] == "stale"
                    assert workflow.store.get(run_id, "develop/done") == []
            return await invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
        monkeypatch.setattr(agent, "invoke", recorded)
        run_checks = workflow._checks
        async def actual_checks(*items, **options):
            binding = current_execution()
            if binding:
                checks.append((binding.candidate.id, binding.candidate.source, items[4].id if len(items) > 4 else None))
            return await run_checks(*items, **options)
        monkeypatch.setattr(workflow, "_checks", actual_checks)
        checkpoint = workflow.store.checkpoint
        def saved(run, key, value):
            nonlocal interrupted
            checkpoint(run, key, value)
            if not interrupted and fault == "after_checks" and key.startswith("candidate-verification/") and value.get("status") == "completed":
                ref = CandidateRef.model_validate(value["binding"]["candidate"])
                if workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "final_task_repair":
                    interrupted = True
                    raise asyncio.CancelledError("Completed checks before joint consumer checkpoint")
            if (not interrupted and fault == "after_review_response" and key.startswith("invocation/candidate/final-task-repair/")
                    and "/implementation-review/" in key and value.get("result")):
                interrupted = True
                raise asyncio.CancelledError("Durable independent task response before its consumer checkpoint")
            if interrupted or not key.startswith("candidate/final-task-repair/") or not key.endswith("/candidate"):
                return
            if ((fault == "after_author" and value.get("metadata"))
                    or fault == "after_task_review" and value.get("task_observations", {}).get("T1", {}).get("phase") == "completed"):
                interrupted = True
                raise asyncio.CancelledError("Controlled joint consumer checkpoint interruption")
        monkeypatch.setattr(workflow.store, "checkpoint", saved)
        batch_publish = workflow.verifier._publish_batch
        def completed_batch(run, key, batch):
            nonlocal interrupted
            result = batch_publish(run, key, batch)
            binding = current_execution()
            if (fault == "after_check_batch" and not interrupted and batch.get("phase") == "completed" and binding
                    and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "final_task_repair"):
                interrupted = True
                raise asyncio.CancelledError("Inner check batch completed before outer candidate completion")
            return result
        monkeypatch.setattr(workflow.verifier, "_publish_batch", completed_batch)
        candidate_save = workflow.authoring.candidates._save
        def saved_candidate(ref, data):
            nonlocal interrupted
            joint = data["spec"]["purpose"] == "final_task_repair"
            if joint and not interrupted and fault == "after_git_before_receipt" and data.get("handoff_receipt"):
                from auto_agents_2.workspace import git
                assert git(Path(data["handoff_intent"]["target"]), "rev-parse", "HEAD") == data["commit"]
                assert not workflow.authoring.candidates.record(ref).get("handoff_receipt")
                interrupted = True
                raise asyncio.CancelledError("Fast-forward completed; handoff receipt not saved")
            candidate_save(ref, data)
            if joint and not interrupted and (
                    fault == "after_acceptance" and data.get("acceptance")
                    or fault == "after_commit" and data.get("commit")
                    or fault == "after_handoff" and data.get("handoff_receipt")):
                interrupted = True
                raise asyncio.CancelledError("Controlled accepted candidate persistence interruption")
        monkeypatch.setattr(workflow.authoring.candidates, "_save", saved_candidate)
        return workflow

    monkeypatch.setattr(test_workflow, "engine", configured)
    reserve = final_task_repair.reserve_author
    def reserved(*args, **kwargs):
        nonlocal interrupted
        result = reserve(*args, **kwargs)
        if fault == "after_reservation" and not interrupted:
            interrupted = True
            raise asyncio.CancelledError("Controlled interruption after exactly one origin reservation")
        return result
    monkeypatch.setattr(final_task_repair, "reserve_author", reserved)
    from auto_agents_2.review_evidence import ReviewEvidence
    publish = ReviewEvidence.complete
    def published(self, run, key, rows, **options):
        nonlocal interrupted
        joint = options.get("updates", {}).get("candidate/readme", {}).get("spec", {}).get("purpose") == "final_task_repair"
        if joint and not interrupted and fault == "before_publication":
            interrupted = True
            raise asyncio.CancelledError("Controlled interruption before joint Store publication")
        result = publish(self, run, key, rows, **options)
        if joint and not interrupted and fault == "after_publication":
            interrupted = True
            raise asyncio.CancelledError("Controlled interruption after joint Store publication")
        return result
    monkeypatch.setattr(ReviewEvidence, "complete", published)
    if fault is None:
        await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
    else:
        with pytest.raises(asyncio.CancelledError):
            await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
        assert interrupted
        workflow = state["workflow"]
        rid = workflow.store.current()["id"]
        assert workflow.store.get(rid, "rounds/T1")["round"] == 2
        if fault != "after_publication":
            assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
        else:
            assert workflow.store.get(rid, "readme") and workflow.store.get(rid, "verify/candidate")
            assert workflow.store.get(rid, "recovery/active") is None
        result = await workflow.start(run_id=rid)
        assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    workflow, agent = state["workflow"], state["agent"]
    rid = workflow.store.current()["id"]
    assert (agent.implementations, agent.readmes, agent.final_reviews) == (2, 1, 2)
    assert workflow.store.get(rid, "rounds/T1")["round"] == 2
    assert workflow.store.get(rid, "develop/done") == ["T1"]
    pending = workflow.store.get(rid, "candidate/readme")
    ref = CandidateRef.model_validate(pending["candidate"])
    record = workflow.authoring.candidates.record(ref)
    assert record["spec"]["purpose"] == "final_task_repair"
    assert {"formal_checks", "implementation_review", "final_checks", "final_review"} <= record["gates"].keys()
    assert record["gates"]["formal_checks"] != record["gates"]["final_checks"]
    successor_calls = [row for row in calls if row[1] == ref.source]
    assert len([row for row in successor_calls if row[0] == "implement"]) == 1
    assert len([row for row in successor_calls if row[2] == "implementation"]) == 1
    assert len([row for row in successor_calls if row[0] == "verify"]) == 1
    assert all(row[3] and row[3]["candidate"]["id"] == ref.id for row in successor_calls)
    assert {(identity, source) for identity, source, _ in checks if identity == ref.id} == {(ref.id, ref.source)}
    assert {task for identity, _, task in checks if identity == ref.id} == {"T1", None}
    assert {name: (state["old_source"] / name).read_bytes() for name in state["old_files"]} == state["old_files"]
    from auto_agents_2.models import parse_plan
    plan = parse_plan(workflow.store.get(rid, "plan"))
    saved = workflow.store.get(rid, "develop/task/T1")
    assert all(field in saved for field in ("generation", "authority_sources", "request", "author_input"))
    if workflow.store.get(rid, "skills/policy"):
        assert saved["contracts"]["task_skill_policy"] == workflow.store.get(rid, "skills/policy")["hash"]
    before = (list(calls), list(checks), workflow.store.task_origin_state(rid))
    for base in (saved["base"], saved["commit"]):
        assert await workflow._task(rid, plan.tasks[0], base, plan, saved["request"]) == saved["commit"]
    assert (calls, checks, workflow.store.task_origin_state(rid)) == before


@pytest.mark.parametrize("rejection", ["task_checks", "task_review", "task_evidence", "final_checks", "final_review"])
async def test_joint_rejection_atomically_hands_over_exact_child_without_acceptance(tmp_path, monkeypatch, rejection):
    import sys

    from authority_review_fixtures import authority_review

    from auto_agents_2.candidate_final_recovery import require
    from auto_agents_2.models import Command
    from auto_agents_2.recovery import FailureRecord
    create = test_workflow.engine
    state, check_calls = {}, []
    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        state["workflow"] = workflow
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        if rejection == "task_evidence":
            from auto_agents_2 import check_production
            from auto_agents_2.verification import passed
            observe = check_production.observe
            def production_gap(*items, **options):
                binding = current_execution()
                if (options.get("task") is not None and binding
                        and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "final_task_repair"):
                    assert passed(items[2])
                    raise check_production.ProductionGap("EXAMPLE_REQUIRED_PRODUCTION_CONTRACT_MISSING", kind="contract")
                return observe(*items, **options)
            monkeypatch.setattr(check_production, "observe", production_gap)
        agent = workflow.agent
        respond = agent._respond
        async def proposal(stage, context, schema, work, run, operation, fresh=False):
            result = await respond(stage, context, schema, work, run, operation, fresh)
            if stage == "plan" and rejection == "final_checks":
                result = result.model_copy(update={"final_checks": [*result.final_checks, Command(argv=[sys.executable, "-c",
                    "from pathlib import Path; raise SystemExit(0 if 'return 5' in Path('calc.py').read_text() else 7)"])]})
            if stage == "implement" and agent.implementations == 2 and rejection == "task_checks":
                result = result.model_copy(update={"changes": [row.model_copy(update={"content": "def add(a,b):\n    return a - b\n"})
                    if row.path == "calc.py" else row for row in result.changes]})
            if ((stage == "verify" and agent.final_reviews == 2 and rejection == "final_review")
                    or stage == "review" and context.get("review_kind") == "implementation"
                    and agent.implementations == 2 and rejection == "task_review"):
                return authority_review(context, approved=False, summary="Controlled independent joint refusal")
            return result
        monkeypatch.setattr(agent, "_respond", proposal)
        checks = workflow._checks
        async def actual(*items, **options):
            check_calls.append((str(items[2]), items[4].id if len(items) > 4 else None))
            return await checks(*items, **options)
        monkeypatch.setattr(workflow, "_checks", actual)
        resume = workflow.recovery.resume
        async def pause_at_child(run):
            active = workflow.store.get(run, "recovery/active")
            if active and active["failure"]["evidence"].get("joint_owner"):
                bound = require(workflow, run, FailureRecord.model_validate(active["failure"]))
                state.update(active=active, bound=bound)
                raise asyncio.CancelledError("Pause at durable successor recovery ownership")
            return await resume(run)
        monkeypatch.setattr(workflow.recovery, "resume", pause_at_child)
        return workflow
    monkeypatch.setattr(test_workflow, "engine", configured)
    with pytest.raises(asyncio.CancelledError):
        await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
    workflow = state["workflow"]
    rid = workflow.store.current()["id"]
    active, bound = state["active"], state["bound"]
    owner = active["failure"]["evidence"]["joint_owner"]
    record = workflow.store.get(rid, owner)
    child = CandidateRef.model_validate(bound["candidate"])
    assert child.model_dump() != record["input"]["candidate"]
    assert record["phase"] == bound["pending"]["phase"] == "rejected"
    assert not workflow.authoring.candidates.record(child).get("acceptance")
    permit = workflow.store.get(rid, record["input"]["permit"])
    assert permit["phase"] == "completed" and permit["outcome"]["status"] == "rejected"
    assert permit["outcome"]["candidate_final_source"] == active["failure"]["evidence"]["candidate_final_source"]
    assert workflow.store.get(rid, "recovery/cycles/" + permit["cycle_id"])["phase"] == "completed"
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    assert workflow.store.get(rid, "develop/done") == [] and workflow.store.get(rid, "rounds/T1")["round"] == 2
    assert workflow.agent.implementations == 2 and workflow.agent.readmes == 1
    if rejection == "task_evidence":
        failure = active["failure"]
        original_failure = failure["evidence"]["joint_failure"]
        assert failure["kind"] == original_failure["kind"] == "contract"
        assert failure["reason_code"] == original_failure["reason_code"] == "check_production_gap"
        for field in ("verification_error", "verification_assessment", "checks"):
            assert failure["evidence"][field] == original_failure["evidence"][field]
        assert failure["evidence"]["verification_error"] == "EXAMPLE_REQUIRED_PRODUCTION_CONTRACT_MISSING"
        assert all(row["exit_code"] == 0 for row in failure["evidence"]["checks"])
    before = list(check_calls)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, "recovery/active") == active and check_calls == before
    assert workflow.agent.implementations == 2 and workflow.store.get(rid, "rounds/T1")["round"] == 2


@pytest.mark.parametrize("fault", ["reviewed_report", "consumer_replaced", "publication_rollback"])
async def test_joint_publication_does_not_borrow_changed_evidence_or_partially_publish(tmp_path, monkeypatch, fault):
    from auto_agents_2.errors import AA2Error
    from auto_agents_2.review_evidence import ReviewEvidence
    create = test_workflow.engine
    state = {}
    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        state["workflow"] = workflow
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        verify = workflow._verify_final
        async def verified(*items, **options):
            result = await verify(*items, **options)
            ref = options.get("candidate_ref")
            if (fault == "reviewed_report" and ref
                    and workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "final_task_repair"):
                owner = workflow.authoring.candidates.record(ref)["spec"]["contracts"]["final_task_repair"]
                pending = workflow.store.get(ref.run, owner + "/candidate")
                report = pending["task_observations"]["T1"]["checks"][0]["report"]
                assert report["hash"] not in {row.get("report", {}).get("hash") for row in result["checks"]}
                (workflow.artifacts.root / report["hash"][:2] / report["hash"]).write_bytes(b"EXAMPLE_CORRUPTED_OLD_TASK_REPORT")
                workflow.authoring.candidates.verify_seal(ref, ref.seal)  # Source V did not change.
                state.update(injected=True, child=ref)
            return result
        monkeypatch.setattr(workflow, "_verify_final", verified)
        put = workflow.store._put
        def fail_mid_transaction(db, rid, key, value):
            if fault == "publication_rollback" and state.get("publishing") and key == "readme" and not state.get("injected"):
                state["injected"] = True
                raise OSError("Controlled failure after the first joint consumer write")
            return put(db, rid, key, value)
        monkeypatch.setattr(workflow.store, "_put", fail_mid_transaction)
        return workflow
    monkeypatch.setattr(test_workflow, "engine", configured)
    publish = ReviewEvidence.complete
    def publication(self, rid, key, rows, **options):
        pending = options.get("updates", {}).get("candidate/readme", {})
        if pending.get("spec", {}).get("purpose") == "final_task_repair":
            state.update(publishing=True, child=CandidateRef.model_validate(pending["candidate"]))
            if "before" not in state:
                state["before"] = {name: self.store.get(rid, name) for name in options["updates"]}
            if fault == "consumer_replaced" and not state.get("injected"):
                replacement = {"phase": "pending", "observation": "EXAMPLE_OTHER_CONSUMER", "checks": []}
                self.store.checkpoint(rid, "develop/review-evidence/T1", replacement)
                state.update(injected=True, replacement=replacement)
        return publish(self, rid, key, rows, **options)
    monkeypatch.setattr(ReviewEvidence, "complete", publication)
    with pytest.raises(AA2Error):
        await original.test_real_final_review_repair_reexecutes_checks_and_waits_for_new_acceptance(tmp_path, monkeypatch, None)
    assert state.get("injected")
    workflow = state["workflow"]
    rid = workflow.store.current()["id"]
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    assert workflow.store.get(rid, "rounds/T1")["round"] == 2 and workflow.store.get(rid, "develop/done") == []
    assert workflow.agent.implementations == 2 and workflow.agent.readmes == 1
    if fault == "reviewed_report":
        assert not workflow.authoring.candidates.record(state["child"]).get("acceptance")
    elif fault == "consumer_replaced":
        assert workflow.store.get(rid, "develop/review-evidence/T1") == state["replacement"]
    else:
        assert {name: workflow.store.get(rid, name) for name in state["before"]} == state["before"]
        result = await workflow.start(run_id=rid)
        assert result["status"] == "SUCCEEDED"
        assert (workflow.agent.implementations, workflow.agent.readmes, workflow.agent.final_reviews) == (2, 1, 2)
