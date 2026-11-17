"""Formal task checks reuse the unchanged authored directory and original round."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan


async def test_normal_reentry_runs_original_task_checks_once_on_original_source_before_review(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_checks as checks_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    original, observed, directories = checks_owner.run, [], []
    actual_check = workflow.verifier._check
    async def on_original(command, workspace, *args, **kwargs):
        assert str(workspace) == ref.source
        assert workflow.authoring.candidates.record(ref)['writer'] == before[0]['writer']
        workflow.authoring.candidates.verify_seal(ref, ref.seal)
        directories.append(str(workspace))
        return await actual_check(command, workspace, *args, **kwargs)
    async def after_checks(*args):
        result = await original(*args)
        if result is not None:
            observed.append(result)
            raise asyncio.CancelledError('Actual formal checks and producer completed before independent review')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(checks_owner, 'run', after_checks)
    monkeypatch.setattr(workflow.verifier, '_check', on_original)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == 1 and directories == [ref.source]
    result = observed[0]
    assert result['problem'] is None
    assert len(result['checks']) == 1
    checked = result['checks'][0]
    assert checked['exit_code'] == checked['process_exit_code'] == 0
    assert checked['report_status'] == 'valid' and checked['tests'] == 1
    assert workflow.store.get(rid, key + '/task-checks') == result
    inputs = workflow.store.get(rid, key + '/task-checks-input')
    assert inputs['candidate'] == ref.model_dump()
    assert inputs['execution']['commands'] == result['batch']['commands']
    assert workflow.store.get(rid, inputs['producer']) == result['producer']
    assert workflow.store.get(rid, inputs['batch']) == result['batch']
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'execution_ready'
    assert len(commands) == 1
    receipt = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    raw = receipt['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    task, saved = plan.tasks[0], workflow.store.get(rid, 'develop/task/T1')
    async def no_checks(*args, **kwargs):
        pytest.fail('Completed source-bound checks must not run again')
    def no_put(*args, **kwargs):
        pytest.fail('Completed checks proof must be consumed without artifacts/checkpoints')
    monkeypatch.setattr(workflow, '_checks', no_checks)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.store, 'checkpoints', no_put)
    assert await original(workflow, rid, task, plan, saved, environment) == result
    assert directories == [ref.source]
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def completed_verifier_case(tmp_path, monkeypatch, *, after_result=None):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    original, results = workflow._checks, []
    async def cut_after_verifier(*args, **kwargs):
        value = await original(*args, **kwargs)
        results.extend(value)
        if after_result:
            after_result(workflow, rid, ref, value)
            return value
        raise asyncio.CancelledError('Actual verifier wrapper/batch completed before owner publication')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow, '_checks', cut_after_verifier)
    if after_result:
        from auto_agents_2 import candidate_preparation_checks as checks_owner
        owner_run = checks_owner.run
        async def after_owner(*args):
            value = await owner_run(*args)
            if value is not None:
                raise asyncio.CancelledError('Actual evidence assessment retained before task review')
            return value
        monkeypatch.setattr(checks_owner, 'run', after_owner)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert results
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    return workflow, rid, ref, commands, plan, environment, results


async def test_completed_verifier_record_cut_reconciles_once_and_report_loss_rejects_without_checks(tmp_path, monkeypatch):
    from auto_agents_2.candidate_preparation_checks import run

    workflow, rid, ref, commands, plan, environment, _ = await completed_verifier_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    assert workflow.store.get(rid, key + '/task-checks') is None
    budgets = workflow.store.task_origin_state(rid)
    async def no_checks(*args, **kwargs):
        pytest.fail('The actual completed verifier must not be called again')
    def no_put(*args, **kwargs):
        pytest.fail('Completed verifier reconciliation needs no new artifacts')
    monkeypatch.setattr(workflow, '_checks', no_checks)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    saved = workflow.store.get(rid, 'develop/task/T1')
    result = await run(workflow, rid, plan.tasks[0], plan, saved, environment)
    assert result['problem'] is None and result['checks'][0]['tests'] == 1
    assert await run(workflow, rid, plan.tasks[0], plan, saved, environment) == result
    pointer = result['checks'][0]['report']
    (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    with pytest.raises(StateConflict):
        await run(workflow, rid, plan.tasks[0], plan, saved, environment)
    assert workflow.store.get(rid, key + '/task-checks') == result
    assert workflow.store.task_origin_state(rid) == budgets
    assert len(commands) == 1


@pytest.mark.parametrize('damage', ['producer', 'batch'])
async def test_completed_verifier_before_owner_publication_cannot_adopt_changed_evidence(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_preparation_checks import run

    workflow, rid, ref, commands, plan, environment, _ = await completed_verifier_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    inputs = workflow.store.get(rid, key + '/task-checks-input')
    slot = inputs[damage]
    original = workflow.store.get(rid, slot)
    changed = deepcopy(original)
    changed['checks'][0]['output'] = 'Substituted completed observation'
    if damage == 'batch':
        with pytest.raises(StateConflict, match='cannot be overwritten'):
            workflow.store.checkpoint(rid, slot, changed)
        assert workflow.store.get(rid, slot) == original
        # Explicit evidence-loss/replacement injection; the normal completed
        # producer contract above remains immutable and is not weakened.
        workflow.store.invalidate(rid, [slot])
    workflow.store.checkpoint(rid, slot, changed)
    budgets = workflow.store.task_origin_state(rid)
    async def no_checks(*args, **kwargs):
        pytest.fail('Changed completed evidence must be refused before verifier replay')
    monkeypatch.setattr(workflow, '_checks', no_checks)
    with pytest.raises(StateConflict):
        await run(workflow, rid, plan.tasks[0], plan, workflow.store.get(rid, 'develop/task/T1'), environment)
    assert workflow.store.get(rid, slot) == changed
    assert workflow.store.get(rid, key + '/task-checks') is None
    assert workflow.store.task_origin_state(rid) == budgets
    assert len(commands) == 1


async def test_report_loss_at_verifier_return_retains_exact_evidence_failure_without_gate_or_retry(tmp_path, monkeypatch):
    def lose_report(workflow, rid, ref, results):
        pointer = results[0].report
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    workflow, rid, ref, commands, _, _, results = await completed_verifier_case(tmp_path, monkeypatch, after_result=lose_report)
    result = workflow.store.get(rid, PREFIX + ref.id + '/task-checks')
    assert result['checks'] == [row.model_dump() for row in results]
    assert result['checks'][0]['exit_code'] == result['checks'][0]['process_exit_code'] == 0
    assert result['problem']['kind'] == 'evidence'
    assert result['problem']['reason_code'] == 'evidence_unavailable'
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'execution_ready'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(commands) == 1


@pytest.mark.parametrize('boundary', ['storage', 'log_open'])
async def test_checks_last_await_budget_drift_refuses_before_real_verifier_spawn(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2.verification import AsyncLog

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    changes = []
    def drift():
        if workflow.store.get(rid, key + '/task-checks-input') is not None and not changes:
            value = workflow.store.get(rid, 'rounds/T1')
            value['stalled'] = 47
            workflow.store.checkpoint(rid, 'rounds/T1', value)
            changes.append(value)
    if boundary == 'storage':
        original = workflow._storage_boundary
        async def after_storage(run, phase, *args, **kwargs):
            result = await original(run, phase, *args, **kwargs)
            if phase == 'verification':
                drift()
            return result
        monkeypatch.setattr(workflow, '_storage_boundary', after_storage)
    else:
        original = AsyncLog.open
        async def after_open(self, *args, **kwargs):
            result = await original(self, *args, **kwargs)
            drift()
            return result
        monkeypatch.setattr(AsyncLog, 'open', after_open)
    spawn = workflow.verifier.sandbox.spawn
    async def no_check_spawn(*args, **kwargs):
        if workflow.store.get(rid, key + '/task-checks-input') is not None:
            pytest.fail('Last await drift must refuse before the actual verifier spawn')
        return await spawn(*args, **kwargs)
    monkeypatch.setattr(workflow.verifier.sandbox, 'spawn', no_check_spawn)
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changes and workflow.store.get(rid, 'rounds/T1') == changes[0]
    assert workflow.store.get(rid, key + '/task-checks') is None
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'execution_ready'
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(commands) == 1
