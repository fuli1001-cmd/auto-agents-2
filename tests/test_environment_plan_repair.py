"""A missing generated input enters, completes and consumes a reviewed plan amendment."""
import sys
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract, evidence_review, seed_requirements
from plan_proposal_fixtures import EvidencePlanPatch, proposal_response
from test_candidate_workspace import sealed
from test_ordinary_provider_ticket import product, source  # noqa: F401
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateSpec, source_identity_scope
from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.models import Command, ImplementationMetadata, PlanResult, TaskSpec, parse_plan
from auto_agents_2.plan_revision import PlanPatch, materialize_plan
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.util import digest
from auto_agents_2.workspace import git, tree_hash


class GeneratorPlanAgent(CodingAgent):
    async def _respond(self, stage, context, schema, *args, **kwargs):
        if schema is EvidencePlanPatch:
            task = parse_plan(context["plan"]).tasks[0].model_copy(deep=True)
            task.checks[0].inputs.extend(context["generator_input_gap"]["generator_outputs"])
            patch = PlanPatch(base_revision=context["base_revision"], failure_ids=[context["failure"]["id"]],
                              reason="Declare the missing generated check input", document="# Reviewed preparation",
                              upsert_tasks=[task], evidence_contract=empty_contract(context))
            return proposal_response(patch, context, schema)
        if context.get("review_kind") == "plan_patch":
            return evidence_review(context)
        return await super()._respond(stage, context, schema, *args, **kwargs)


@pytest.mark.parametrize("supplement", [False, True], ids=["original", "supplement"])
async def test_resume_through_reviewed_input_amendment_without_reauthoring(product, monkeypatch, supplement):
    native_engine, source, alias, kind, policy = product
    agent = GeneratorPlanAgent()
    workflow = engine(source.project, agent)
    store, candidates = workflow.store, workflow.authoring.candidates
    run = source.run
    base = source.base
    integration = workflow.workspaces.allocate(run, "integration", base)
    task = TaskSpec(id="service", origin_id="service", title="Service", description="Own the manifest",
                    requirement_ids=["R1"], allowed_paths=["package.json"], acceptance=["keep the check"],
                    checks=[Command(argv=[sys.executable, "-B", "-c",
                        "from pathlib import Path; assert Path('package-lock.json').is_file()"], inputs=["package.json"])])
    plan = PlanResult(summary="prepare", document="# Initial plan", tasks=[task], final_checks=task.checks)
    seed_requirements(workflow, run, plan)
    store.checkpoints(run, {"plan": plan.model_dump(), "authority/protocol": 1, "task_origins": {"service": "service"}})
    materialize_plan(store, run, integration, plan)
    base = workflow.workspaces.checkpoint(integration, "refs/aa2/fixture/plan", "accepted plan")
    contracts = {"task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
                 "authority": digest(workflow.authority.identity(run)), "task_skill_policy": policy["hash"]}
    spec = CandidateSpec.for_run(store, run=run, operation="develop/task/service", stage="implement", purpose="implementation",
                         task=task.id, origin=task.origin_id, revision="1", generation=1, allowed_paths=task.allowed_paths,
                         contracts=contracts)
    ref = sealed(candidates, candidates.create(spec, base),
                 lambda work: (work / "package.json").write_text('{"name":"example","version":"1.0.0"}'))
    candidates.precheck(ref)
    request = {"task": task.model_dump(), "project": {}}
    await workflow.authoring.review_protection(ref, request)
    data = candidates.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        source = tree_hash(Path(ref.source))
    saved = {"output_protocol": spec.protocol, "phase": "sealed", "candidate": ref.model_dump(), "base": base,
             "workspace": ref.source, "source_hash": source, "contracts": contracts, "generation": 1,
             "authority_sources": workflow.authority.identity(run), "request": request,
             "implementation": ImplementationMetadata(summary="Prepared the manifest").model_dump()}
    store.checkpoints(run, {spec.operation: saved, "rounds/service": {"round": 1},
        "task_state/service": {"version": 1, "revision": 1, "implementation": "in_progress", "evidence": "absent"}})
    tickets = []
    invoke = agent.invoke

    async def check_ticket(stage, context, schema, work, rid, operation, fresh=False, *, access=None):
        ticket = native_engine.agent.ordinary_ticket(stage, context, schema, work, rid, operation, fresh, access)
        tickets.append((ticket.purpose, ticket.role))
        return await invoke(stage, context, schema, work, rid, operation, fresh, access=access)

    with pytest.raises(RecoveryNeeded) as missing:
        await workflow._candidate_environment(ref, run, plan, request)
    workflow.recovery.submit(run, missing.value.failure)
    monkeypatch.setattr(agent, "invoke", check_ticket)
    from test_ordinary_dispatch import fixture_runtime, launch
    if supplement:
        fixture_runtime(native_engine, alias, kind, monkeypatch, response="{}", case="authority-completion")
        invoke_stage = workflow._invoke

        async def native_amendment_review(stage, context, schema, work, rid, operation, *args, **kwargs):
            if not operation.startswith("recovery/patch-review/"):
                return await invoke_stage(stage, context, schema, work, rid, operation, *args, **kwargs)
            assert store.get(rid, "plan") == plan.model_dump()
            workflow.agent = native_engine.agent
            try:
                result = await invoke_stage(stage, context, schema, work, rid, operation, *args, **kwargs)
            finally:
                workflow.agent = agent
            saved_review = store.get(rid, "invocation/" + operation)
            progress = store.get(rid, saved_review["completion"])
            assert result.approved and len(progress["items"]) >= 2 and progress["round"] >= 3
            assert store.get(rid, "provider-result/" + operation) is None
            first = store.get(rid, "infra/" + operation + "/" + alias)
            assert first["pending"] and store.get(rid, "provider-cleanup/" + first["attempt"])["status"] == "cleaned"
            assert store.get(rid, "plan") == plan.model_dump()
            return result

        monkeypatch.setattr(workflow, "_invoke", native_amendment_review)
        with launch.controller_lock(store.root):
            await workflow.recovery.resume(run)
    else:
        await workflow.recovery.resume(run)
    amended = parse_plan(store.get(run, "plan"))
    assert amended.tasks[0].checks[0].inputs == ["package.json", "package-lock.json"]
    assert store.get(run, "plan_revision/current")["revision"] == 2
    assert store.get(run, spec.operation)["phase"] == "reverify"
    assert not store.pending(run)
    if supplement:
        # The activation is complete. The task's private Git merge is a separate gate.
        assert tickets == [("plan_amendment", "author")]
        return

    async def write_lock(argv, cwd, env, writes, reads, environment, *, completion):
        (cwd / "package-lock.json").write_text('{"lockfileVersion":3}')
        completion.update(status="cleaned", identity="fixture-npm-command")

    async def no_install(binding, environment, directory):
        assert (Path(binding.candidate.source) / "package-lock.json").is_file()

    workflow.environments.generate_candidate_lock = EnvironmentManager.generate_candidate_lock.__get__(workflow.environments)
    workflow.environments.generate_candidate_types = EnvironmentManager.generate_candidate_types.__get__(workflow.environments)
    monkeypatch.setattr(workflow.environments, "_npm_command", write_lock)
    monkeypatch.setattr(workflow.environments, "install_candidate_node", no_install)
    base = git(integration, "rev-parse", "HEAD")
    context = {"specification": store.get(run, "clarify")}
    commit = await workflow._candidate_task(run, amended.tasks[0], base, amended, context)
    assert await workflow._candidate_task(run, amended.tasks[0], base, amended, context) == commit
    continued = store.get(run, spec.operation)
    assert continued["candidate"]["id"] != ref.id
    assert (Path(continued["workspace"]) / "package.json").read_bytes() == (Path(ref.source) / "package.json").read_bytes()
    assert not (Path(ref.source) / "package-lock.json").exists()
    assert store.get(run, "rounds/service")["round"] == 1
    assert tickets == [("plan_amendment", "author"), ("plan_review", "read_only"),
                       ("protection_review", "read_only"), ("protection_review", "read_only"),
                       ("implementation_review", "read_only")]
