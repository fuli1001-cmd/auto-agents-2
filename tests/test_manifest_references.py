import sys

import pytest
from authority_review_fixtures import seed_original
from test_runtime import configured
from test_workflow import CodingAgent, engine

from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import Command, PlanResult, TaskSpec
from auto_agents_2.planning import validate_plan
from auto_agents_2.sandbox import SandboxRunner


def plan(**fields):
    check = Command(argv=[sys.executable, "-m", "pytest", "-q", "tests"], expected_tests=1)
    task = TaskSpec(id="T1", title="addition", description="implement addition", requirement_ids=["R1"],
                    allowed_paths=["calc.py", "tests"], acceptance=["sum"], checks=[check])
    return PlanResult(summary="plan", document="plan", tasks=[task], final_checks=[check],
                      runtime_probes=[Command(argv=[sys.executable, "-c", "import calc"])], **fields)


@pytest.mark.parametrize("field,value", [
    ("environment_file", "name: example\ndependencies:\n  - python=3.12\n"),
    ("requirements_file", "fastapi>=0.115,<1\npytest>=8,<9\n"),
    ("environment_file", "/tmp/environment.yml"),
    ("requirements_file", "../requirements.txt"),
])
def test_plan_rejects_manifest_contents_and_external_paths(field, value):
    with pytest.raises(AA2Error, match=field + ".*relative file path"):
        validate_plan(plan(**{field: value}), {"R1"})


def test_plan_accepts_relative_manifests_before_implementation_creates_them():
    validate_plan(plan(environment_file="config/environment.yml", requirements_file="dependencies/dev.in"), {"R1"})
    validate_plan(plan(), {"R1"})


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["environment_file", "requirements_file"])
async def test_environment_rejects_inline_selector_without_installing_or_echoing_contents(tmp_path, field):
    config, store = configured(tmp_path)
    manager = EnvironmentManager(config, SandboxRunner(store.root, _test_unconfined=True))
    invoked = False

    async def prepare(*args):
        nonlocal invoked
        invoked = True
        raise AssertionError("Must validate selectors before preparing an environment")

    manager._prepare = prepare
    body = "private diagnostic fixture\nnot a filename\n"
    with pytest.raises(AA2Error, match=field + ".*relative file path") as caught:
        await manager.ensure(tmp_path, "python", **{field: body})
    assert body not in str(caught.value) and not invoked


@pytest.mark.asyncio
async def test_invalid_plan_selector_replans_before_review_and_development(tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path

    from test_decisions import ApprovingAgent

    from auto_agents_2.candidate_workspace import CandidateRef

    class Agent(ApprovingAgent):
        corrected = False
        reviews = 0

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if operation == "plan-review":
                self.reviews += 1
            result = await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)
            if stage == "plan":
                if self.corrected:
                    assert "environment_file" in context["feedback"]["reason"]
                    result.environment_file = "environment.yml"
                else:
                    result.environment_file = "dependencies:\n  - python=3.12\n"
            return result

    reached = []
    async def stop(*args):
        reached.append(True)
        raise asyncio.CancelledError()

    agent = Agent()
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Add two numbers")
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, agent)
    workflow._develop = stop
    rejected = []
    controller_replan = workflow._controller_replan
    def pause_after_rejection(rid, failure):
        assert failure.stage == "plan" and "environment_file" in failure.reason
        rejected.append(failure.reason)
        controller_replan(rid, failure)
        raise asyncio.CancelledError()
    with monkeypatch.context() as paused:
        paused.setattr(workflow, "_controller_replan", pause_after_rejection)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
    rid = workflow.store.current(unfinished=True)["id"]
    assert len(rejected) == 1 and not reached
    assert agent.reviews == 0 and workflow.store.get(rid, "plan") is None
    retained = workflow.store.get(rid, "candidate/plan")
    original = CandidateRef.model_validate(retained["candidate"])
    original_bytes = (Path(original.source) / "docs/aa2/plan.md").read_bytes()
    assert not workflow.authoring.candidates.record(original).get("acceptance")
    agent.corrected = True
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert agent.reviews == 1 and reached == [True]
    assert not any(stage == "implement" for stage, _ in agent.calls)
    assert workflow.store.get(rid, "candidate/plan")["candidate"]["id"] != original.id
    workflow.authoring.candidates.verify_seal(original, original.seal)
    assert (Path(original.source) / "docs/aa2/plan.md").read_bytes() == original_bytes
    assert not workflow.authoring.candidates.record(original).get("acceptance")


@pytest.mark.asyncio
async def test_repairing_saved_selector_resumes_applied_task_without_new_implementation(tmp_path):
    from copy import deepcopy

    from auto_agents_2.models import ImplementationResult
    from auto_agents_2.workspace import apply_prepared, prepare_changes, tree_hash

    agent = CodingAgent()
    workflow = engine(tmp_path, agent)
    rid = workflow.store.admit("addition", {})["id"]
    seed_original(workflow, rid)
    proposal = plan(environment_file="dependencies:\n  - python=3.12\n")
    task = proposal.tasks[0]
    store = workflow.store
    base = workflow.workspaces.committed_baseline(rid, "main")
    work = workflow.workspaces.allocate(rid, "T1-p0", base)
    context = {"specification": {"description": "addition"}}
    task_key = "develop/task/T1"

    # Seed a real pre-protocol applied task. Asking the current entry point to
    # start from nothing would exercise its direct-edit candidate route instead.
    prior_proposal = await agent._respond("implement", {"task": task.model_dump()}, ImplementationResult,
        work, rid, task_key)
    prepared = prepare_changes(work, prior_proposal.changes, task.allowed_paths, protected=False)
    apply_prepared(work, prepared)
    counters = {"round": 1, "stalled": 0, "failure": ""}
    saved = {"phase": "applied", "workspace": str(work), "source_hash": tree_hash(work),
             "implementation": prior_proposal.model_dump(), "patch": prepared,
             "authority_sources": workflow.authority.identity(rid), "observation_id": ["implementation", "T1", 1]}
    store.checkpoints(rid, {"plan": proposal.model_dump(), task_key: deepcopy(saved), "rounds/T1": counters,
                           "task_state/T1": {"version": 1, "revision": 1, "implementation": "in_progress",
                                             "evidence": "absent"}})
    prepare = workflow._environment
    installed = []

    async def validate_environment(work, run_id, current_plan):
        validate_plan(current_plan, {"R1"})
        installed.append(current_plan.environment_file)
        return await prepare(work, run_id, current_plan)

    workflow._environment = validate_environment
    with pytest.raises(AA2Error, match="environment_file"):
        await workflow._task(rid, task, base, proposal, context)
    before = store.get(rid, task_key)
    assert before["phase"] == "applied" and before["source_hash"] == saved["source_hash"]
    assert before["patch"] == prepared and not installed
    assert store.get(rid, "rounds/T1") == counters

    corrected = proposal.model_copy(update={"environment_file": "environment.yml"})
    validate_plan(corrected, {"R1"})
    store.checkpoint(rid, "plan", corrected.model_dump())
    await workflow._task(rid, task, base, corrected, context)
    assert installed == ["environment.yml"]
    assert sum(stage == "implement" for stage, _ in agent.calls) == 1
    assert store.get(rid, "rounds/T1") == counters
    accepted = store.get(rid, task_key)
    assert accepted["commit"] and accepted["phase"] == "tested"  # Historical task wire keeps its verified phase.
    assert store.get(rid, "task_state/T1")["implementation"] == "accepted"
    assert accepted["source_hash"] == saved["source_hash"]
    assert accepted["checks"] and all(row["exit_code"] == 0 for row in accepted["checks"])
