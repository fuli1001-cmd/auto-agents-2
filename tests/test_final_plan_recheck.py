"""Checks-only final plan amendments cannot spend another implementation round."""
from pathlib import Path

import pytest
from test_dispatched_repair_order import RepairOrderAgent
from test_workflow import engine

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.sandbox import SandboxRunner


@pytest.mark.parametrize("fault", [None, "created", "initialized", "ff", "published",
                                   "initialized_source_drift", "initialized_answer_drift", "ff_source_drift"])
async def test_checks_only_final_plan_uses_readonly_joint_episode_on_same_source(tmp_path, monkeypatch, fault):
    import asyncio

    from auto_agents_2.review_evidence import ReviewEvidence
    from auto_agents_2.workspace import git
    class Agent(RepairOrderAgent):
        async def _respond(self, stage, context, schema, work, *args, **kwargs):
            if stage == "implement" and context["task"]["id"] == "C" and self.implementations.count("C") == 2:
                raise AssertionError("Checks-only plan advance cannot dispatch a third C author")
            if context.get("review_kind") == "implementation" and self.patch_calls:
                assert context["reverification"] is True
                reviews.append((context["task"]["id"], str(work)))
                assert (work / "child.py").read_text() == "value = 2\n"
            result = await super()._respond(stage, context, schema, work, *args, **kwargs)
            if stage == "plan" and context.get("plan_patch"):
                previous = parse_plan(context["plan"])
                # Preserve the implementation contract exactly; add only the
                # missing formal compile check from the existing final contract.
                result.upsert_tasks[0].description = previous.tasks[1].description
            return result

    project = tmp_path / "project"
    project.mkdir()
    request = tmp_path / "request.md"
    request.write_text("Add two numbers")
    agent, reviews, checks = Agent(), [], []
    workflow = engine(project, agent)
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    check = workflow._checks

    async def actual_checks(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "final_task_recheck":
            checks.append((binding.candidate.id, binding.candidate.source, args[4].id if len(args) > 4 and args[4] else None))
        return await check(*args, **kwargs)

    monkeypatch.setattr(workflow, "_checks", actual_checks)
    generate = workflow.authoring.generate

    async def no_inspection_author(spec, *args, **kwargs):
        assert spec.purpose != "final_task_recheck", "Readonly initialization is not an author proposal"
        return await generate(spec, *args, **kwargs)

    monkeypatch.setattr(workflow.authoring, "generate", no_inspection_author)
    paused, creations, initializations = {}, [], []
    create = workflow.authoring.candidates.create

    def created(spec, *args, **kwargs):
        ref = create(spec, *args, **kwargs)
        if spec.purpose == "final_task_recheck":
            creations.append(ref.id)
            with pytest.raises(StateConflict, match="cannot issue an author lease"):
                workflow.authoring.candidates.begin_write(ref, attempt="forbidden-before-initialization")
            if fault == "created" and not paused:
                paused["ref"] = ref
                raise asyncio.CancelledError("Candidate created before inspection-input receipt")
        return ref

    monkeypatch.setattr(workflow.authoring.candidates, "create", created)
    initialize = workflow.authoring.candidates.initialize_recheck

    def initialized(ref):
        result = initialize(ref)
        if workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "final_task_recheck":
            initializations.append(ref.id)
            if fault and fault.startswith("initialized") and not paused:
                paused["ref"] = ref
                raise asyncio.CancelledError("INITIALIZED persisted before preparation continues")
        return result

    monkeypatch.setattr(workflow.authoring.candidates, "initialize_recheck", initialized)
    save = workflow.authoring.candidates._save

    def after_ff(ref, value):
        if (fault and fault.startswith("ff") and not paused and value["spec"]["purpose"] == "final_task_recheck"
                and value.get("handoff_receipt")):
            assert git(Path(value["handoff_intent"]["target"]), "rev-parse", "HEAD") == value["commit"]
            assert not workflow.authoring.candidates.record(ref).get("handoff_receipt")
            paused["ref"] = ref
            raise asyncio.CancelledError("Final FF completed before handoff receipt")
        return save(ref, value)

    monkeypatch.setattr(workflow.authoring.candidates, "_save", after_ff)
    publish = ReviewEvidence.complete

    def published(self, run, key, rows, **options):
        result = publish(self, run, key, rows, **options)
        value = options.get("updates", {}).get("candidate/readme", {})
        if fault == "published" and not paused and value.get("spec", {}).get("purpose") == "final_task_recheck":
            paused["ref"] = CandidateRef.model_validate(value["candidate"])
            raise asyncio.CancelledError("Joint acceptance published before outer workflow continuation")
        return result

    monkeypatch.setattr(ReviewEvidence, "complete", published)
    if fault:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(request))
        rid = workflow.store.current()["id"]
        assert paused and agent.implementations == ["P", "C", "C"]
        assert workflow.store.get(rid, "rounds/C")["round"] == 2
        original_ref = paused["ref"]
        if fault.endswith("drift"):
            before = (list(agent.implementations), list(reviews), list(checks), workflow.store.task_origin_state(rid))
            if "answer" in fault:
                question = workflow.store.request(rid, "clarify/new-input/0", "New requirement", "fixture")
                workflow.store.answer(question["id"], "Preserve the changed requirement")
            else:
                target = (Path(workflow.authoring.candidates.record(original_ref)["handoff_intent"]["target"])
                          if fault.startswith("ff") else Path(original_ref.source))
                (target / "child.py").write_text("Preserve this concurrent postimage\n")
            for _ in range(2):
                with pytest.raises(StateConflict):
                    await workflow.recovery.resume(rid)
            assert before == (agent.implementations, reviews, checks, workflow.store.task_origin_state(rid))
            if "answer" in fault:
                assert workflow.store.question(question["id"])["answer"] == "Preserve the changed requirement"
            else:
                assert (target / "child.py").read_text() == "Preserve this concurrent postimage\n"
            assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
            return
        result = await workflow.start(run_id=rid)
    else:
        result = await workflow.start(str(request))
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
    rid = result["id"]
    assert agent.implementations == ["P", "C", "C"] and agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    assert workflow.store.get(rid, "rounds/P")["round"] == 1
    assert workflow.store.get(rid, "plan_revision/current")["revision"] == 2
    pending = workflow.store.get(rid, "candidate/readme")
    ref = CandidateRef.model_validate(pending["candidate"])
    data = workflow.authoring.candidates.record(ref)
    assert creations == initializations == [ref.id]
    if fault:
        assert original_ref.id == ref.id and original_ref.source == ref.source
    assert data["spec"]["purpose"] == "final_task_recheck" and not data.get("writer")
    assert workflow.artifacts.json(data["initialization_observation"])["kind"] == "controller_baseline_recheck"
    assert {"formal_checks", "implementation_review", "final_checks", "final_review"} <= data["gates"].keys()
    assert sorted(reviews) == [("C", ref.source), ("P", ref.source)]
    assert {row[2] for row in checks} == {"C", "P", None}
    assert {row[:2] for row in checks} == {(ref.id, ref.source)}
    assert Path(ref.source, "child.py").read_text() == "value = 2\n"
    assert workflow.store.get(rid, "develop/done") == ["C", "P"]
    with pytest.raises(StateConflict, match="cannot issue an author lease"):
        workflow.authoring.candidates.begin_write(ref, attempt="forbidden-inspection-writer")
    assert workflow.authoring.candidates.record(ref) == data
    plan = parse_plan(workflow.store.get(rid, "plan"))
    before = (list(agent.implementations), list(reviews), list(checks), workflow.store.task_origin_state(rid))
    for task in plan.tasks:
        saved = workflow.store.get(rid, "develop/task/" + task.id)
        for base in (saved["base"], saved["commit"]):
            assert await workflow._task(rid, task, base, plan, saved["request"]) == saved["commit"]
    assert before == (agent.implementations, reviews, checks, workflow.store.task_origin_state(rid))
    saved = workflow.store.get(rid, "develop/task/C")
    get = workflow.store.get
    for damage in ("permit", "owner"):
        def changed(run, key, default=None):
            import copy
            value = get(run, key, default)
            if run == rid and key == (saved["recovery_permit"] if damage == "permit" else saved["final_task_repair"]):
                value = copy.deepcopy(value)
                if damage == "permit":
                    value["action"]["action"] = "repair"
                else:
                    value["author"]["readonly"] = False
            return value
        with monkeypatch.context() as patch:
            patch.setattr(workflow.store, "get", changed)
            with pytest.raises(StateConflict):
                await workflow._task(rid, next(task for task in plan.tasks if task.id == "C"),
                                     saved["commit"], plan, saved["request"])
    assert before == (agent.implementations, reviews, checks, workflow.store.task_origin_state(rid))
