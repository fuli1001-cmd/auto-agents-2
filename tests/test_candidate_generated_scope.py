"""Controller output scope never becomes permission for an author to write it."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import ControllerContractError, PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import git

candidate = candidate_fixture


@pytest.mark.parametrize("change_lock", [False, True])
async def test_task_repair_inherits_only_exact_controller_generated_lock(candidate, change_lock):
    from test_candidate_runtime import protect

    service, initial, project = candidate
    base = git(project, "rev-parse", "HEAD")
    spec = CandidateSpec(run=initial.run, operation="develop/task/fixture", stage="implement",
        purpose="implementation", generation=1, task="fixture", origin="fixture",
        allowed_paths=["app.py"], generated_paths=["package-lock.json"])
    parent = sealed(service, service.create(spec, base), lambda work: None)
    await protect(service, parent)
    intent = service.begin_derivation(parent, generator="npm-package-lock-only", version="1",
                                      outputs=["package-lock.json"], execution=True)
    (Path(parent.source) / "package-lock.json").write_text('{"lockfileVersion":3}')
    parent, _ = service.finish_derivation(parent, intent, cleanup={"status": "cleaned", "identity": "fixture"})
    await protect(service, parent)
    repair = spec.model_copy(update={"purpose": "task_repair", "generation": 2, "generated_paths": []})

    def edit(work):
        (work / ("package-lock.json" if change_lock else "app.py")).write_text("modified by fixture author")

    ref = sealed(service, service.create(repair, base, parent=parent), edit)
    if change_lock:
        with pytest.raises(PolicyViolation, match="outside its accepted scope"):
            service.precheck(ref)
    else:
        await protect(service, ref)
        assert service.artifacts.json(service.record(ref)["precheck"])["inherited_generated"] == ["package-lock.json"]
        service.execution_binding(ref, [])
    assert (Path(parent.source) / "package-lock.json").read_text() == '{"lockfileVersion":3}'


@pytest.mark.parametrize("case", ["fresh", "legacy-ready", "legacy-occupied", "legacy-registered", "missing-types"])
async def test_preparation_registers_finite_outputs_before_environment_commands(candidate, monkeypatch, case):
    from test_candidate_runtime import protect
    from test_workflow import CodingAgent

    from auto_agents_2.engine import WorkflowEngine
    from auto_agents_2.environment import Environment
    from auto_agents_2.environment_generation import reserve
    from auto_agents_2.models import Command, PlanResult, TaskSpec
    from auto_agents_2.profiles import ProjectProfile
    from auto_agents_2.recovery import RecoveryNeeded, adjudicate
    from auto_agents_2.util import digest

    service, initial, project = candidate
    run = initial.run
    workflow = WorkflowEngine(project, agent=CodingAgent())
    inputs = ["frontend/package-lock.json"]
    if case != "missing-types":
        inputs.append("frontend/next-env.d.ts")
    check = Command(argv=["fixture-check"], inputs=inputs)
    task = TaskSpec(id="app", title="app", description="Prepare checks", requirement_ids=["R1"],
                    allowed_paths=["frontend/package.json", "frontend/tsconfig.json"], acceptance=["checks"], checks=[check])
    plan = PlanResult(summary="prepare checks", document="Use managed generation", tasks=[task], final_checks=[check])
    spec = CandidateSpec(run=run, operation="develop/task/app", stage="implement", purpose="implementation",
                         generation=1, task="app", allowed_paths=task.allowed_paths,
                         contracts={"plan": digest(plan.model_dump())})
    ref = service.create(spec, git(project, "rev-parse", "HEAD"))

    def write_inputs(work):
        (work / "frontend").mkdir()
        (work / "frontend/package.json").write_text('{"name":"example","dependencies":{"next":"15.5.0"}}')
        (work / "frontend/tsconfig.json").write_text("{}")

    ref = sealed(service, ref, write_inputs)
    await protect(service, ref)
    store = service.store
    store.checkpoints(run, {"plan": plan.model_dump(), spec.operation: {"candidate": ref.model_dump(),
        "phase": "sealed", "contracts": spec.contracts}})
    key = "candidate-environment/" + ref.id
    if case.startswith("legacy"):
        store.checkpoint(run, key, {"version": 1, "status": "started", "input_seal": ref.seal,
                                   "plan_hash": digest(plan.model_dump())})
        service.prepare_runtime(ref, [{"path": "frontend/node_modules", "role": "dependency"}])
        if case == "legacy-occupied":
            Path(ref.source).parent.joinpath("runtime/frontend/node_modules/file").write_text("unreconciled write")
        if case == "legacy-registered":
            reserve(service, ref, ProjectProfile.detect(Path(ref.source)), plan)
    operations = []
    prepared = Environment(project, "fixture-verified-prefix")

    async def ensure(*args):
        operations.append("prepare")
        return prepared

    async def ready(*args):
        operations.append("verify-ready")
        return prepared

    async def write_lock(argv, cwd, env, writes, reads, environment, *, completion):
        operations.append("lock")
        (cwd / "package-lock.json").write_text('{"lockfileVersion":3}')
        completion.update(status="cleaned", identity="fixture-npm-command")

    async def install(binding, environment, directory):
        operations.append("install")
        assert service.record(binding.candidate)["status"] == "EXECUTION_AUTHORIZED"
        path = Path(ref.source).parent / "runtime/frontend/node_modules/next"
        path.mkdir()
        (path / "package.json").write_text('{"version":"15.5.0"}')

    async def typegen(argv, cwd, env, writes, reads, *, timeout, completion):
        operations.append("types")
        (cwd / "next-env.d.ts").write_text("// This file should not be edited\n")
        completion.update(status="cleaned", identity="fixture-types-command")

    async def review(updated, context):
        operations.append("review")
        return await protect(service, updated)

    async def resolution(work, environment):
        return environment

    monkeypatch.setattr(workflow.environments, "ensure_candidate", ensure)
    monkeypatch.setattr(workflow.environments, "ready_candidate", ready)
    monkeypatch.setattr(workflow.environments, "_npm_command", write_lock)
    monkeypatch.setattr(workflow.environments, "install_candidate_node", install)
    monkeypatch.setattr(workflow.environments, "_command", typegen)
    monkeypatch.setattr(workflow.environments, "with_resolution", resolution)
    monkeypatch.setattr(workflow.authoring, "review_protection", review)
    if case == "missing-types":
        with pytest.raises(RecoveryNeeded) as gap:
            await workflow._candidate_environment(ref, run, plan, {})
        assert adjudicate(gap.value.failure).action == "plan_patch"
        assert gap.value.failure.evidence["generator_outputs"] == {"frontend/next-env.d.ts": "next-typegen"}
        assert store.get(run, key) is None and operations == []
        with pytest.raises(ControllerContractError, match="目标文件"):
            service.begin_derivation(ref, generator="future-generator", version="1", outputs=["unknown.txt"])
        assert not service.record(ref).get("pending_derivation")
    elif case == "legacy-occupied":
        with pytest.raises(StateConflict, match="unfinished"):
            await workflow._candidate_environment(ref, run, plan, {})
        assert operations == [] and store.get(run, key)["status"] == "started"
    else:
        updated, result = await workflow._candidate_environment(ref, run, plan, {})
        assert operations == ["prepare" if case == "fresh" else "verify-ready", "lock", "review", "install", "types", "review"]
        assert result == prepared and updated.id == ref.id
        record = service.record(updated)
        assert record["spec"] == spec.model_dump()
        assert store.get(run, key)["final_seal"] == updated.seal
        assert [service.artifacts.json(item)["outputs"] for item in record["derivations"]] == [[name] for name in inputs]


def plan_source(candidate, *, author_lock=False):
    service, initial, project = candidate
    spec = CandidateSpec(run=initial.run, operation='fixture-plan', stage='plan', purpose='plan_amendment',
        generation=1, allowed_paths=['docs/aa2/plan.md'], generated_paths=['package-lock.json'])
    ref = service.create(spec, git(project, 'rev-parse', 'HEAD'))
    def author(work):
        (work / 'docs/aa2').mkdir(parents=True)
        (work / 'docs/aa2/plan.md').write_text('# Actual plan\n')
        if author_lock:
            (work / 'package-lock.json').write_text('{"lockfileVersion":3}')
    return service, sealed(service, ref, author)


def generated_plan(candidate):
    service, ref = plan_source(candidate)
    service.precheck(ref)
    service.authorize_execution(ref)
    intent = service.begin_derivation(ref, generator='fixture-controller-lock', version='1', outputs=['package-lock.json'])
    Path(ref.source, 'package-lock.json').write_text('{"lockfileVersion":3}')
    updated, receipt = service.finish_derivation(ref, intent,
        cleanup={'status': 'cleaned', 'identity': 'controlled-static-generator-fixture'})
    return service, updated, receipt


def test_exact_completed_controller_delta_is_prechecked_but_still_requires_protection(candidate):
    service, ref, receipt = generated_plan(candidate)
    record = service.record(ref)
    assert record['spec']['allowed_paths'] == ['docs/aa2/plan.md']
    assert service.artifacts.json(receipt)['intent'] in record['derivation_intents']
    assert service.artifacts.json(record['precheck'])['protected_paths'] == ['package-lock.json']
    assert not record.get('acceptance') and not record.get('execution_gate')
    with pytest.raises(StateConflict):
        service.execution_binding(ref, [])


def test_declared_generator_path_does_not_authorize_an_author_write(candidate):
    service, ref = plan_source(candidate, author_lock=True)
    with pytest.raises(PolicyViolation, match='outside its accepted scope'):
        service.precheck(ref)
    assert Path(ref.source, 'package-lock.json').read_text() == '{"lockfileVersion":3}'
    assert service.record(ref)['status'] == 'AUTHOR_SEALED'
    assert not service.record(ref).get('execution_gate')


@pytest.mark.parametrize('damage', ['missing', 'unowned_intent', 'delta', 'cleanup', 'owner', 'output', 'pending', 'generator'])
def test_forged_or_incomplete_derivation_never_admits_extra_source_scope(candidate, damage):
    service, ref, receipt = generated_plan(candidate)
    record = service.record(ref)
    raw = service.artifacts.json(receipt)
    if damage == 'missing':
        record['derivations'] = []
    elif damage == 'pending':
        record['pending_derivation'] = {'unfinished': True}
    else:
        if damage == 'unowned_intent':
            raw['intent'] = service.artifacts.put({'different': 'unreserved'}, 'candidate_derivation_intent')
        elif damage == 'delta':
            raw['delta'] = []
        elif damage == 'cleanup':
            raw['cleanup'] = {'status': 'unknown', 'identity': 'unconfirmed'}
        elif damage == 'owner':
            raw['candidate'] = 'candidate_unrelated'
        elif damage == 'generator':
            raw['generator'] = 'unreserved-generator'
        else:
            raw['outputs'] = ['README.md']
        record['derivations'] = [service.artifacts.put(raw, 'candidate_derivation')]
    service._save(ref, record)
    with pytest.raises(StateConflict):
        service.precheck(ref)
    assert not service.record(ref).get('execution_gate')
    assert not service.record(ref).get('acceptance')


async def test_scope_proof_cannot_be_replaced_after_protection_before_execution(candidate):
    from test_candidate_runtime import protect
    service, ref, _ = generated_plan(candidate)
    await protect(service, ref)
    record = service.record(ref)
    record['derivation_intents'] = []
    service._save(ref, record)
    with pytest.raises(StateConflict, match='scope evidence changed'):
        service.execution_binding(ref, [])
    with pytest.raises(StateConflict, match='scope evidence changed'):
        service.accept(ref, {'output_protocol': 'workspace-files-v1'})
