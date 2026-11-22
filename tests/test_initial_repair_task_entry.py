"""Real task entry reaches a guarded sealed consumer, never generic checks."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from test_candidate_initial_repair import dispatched

from auto_agents_2 import candidate_initial_environment_runtime as runtime
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


@pytest.mark.parametrize('cut', [False, True])
async def test_initial_repair_uses_ordinary_entry_and_exact_task_consumer(tmp_path, monkeypatch, cut):
    workflow, rid, plan, base, failed = await dispatched(tmp_path, monkeypatch, protected_fixture=not cut)
    store, candidates = workflow.store, workflow.authoring.candidates
    task = plan.tasks[0]
    context = {'specification': {}}
    task_key = 'develop/task/' + task.id
    prior, permit_key = CandidateRef.model_validate(failed['candidate']), failed['recovery_permit']
    failed_candidate = deepcopy(candidates.record(prior))
    permit = deepcopy(store.get(rid, permit_key))
    origin = store.task_origin_state(rid)
    calls = []
    managed_calls = []

    async def response(stage, provider_context, schema, *args, **kwargs):
        calls.append(stage)
        if stage == 'implement':
            path = 'environment.yml' if not cut else 'calc.py'
            content = 'dependencies:\n  - python=3.11\n' if not cut else 'def add(a,b):\n    return a + b\n'
            return ImplementationResult(summary='Distinct scoped author output, not acceptance',
                changes=[Change(path=path, content=content)])
        assert stage == 'review'
        return schema.model_validate(authority_review(provider_context, approved=True).model_dump())

    monkeypatch.setattr(workflow.agent, '_respond', response)

    async def no_command(*args, **kwargs):
        managed_calls.append(args)
        pytest.fail('Initial repair consumer admission cannot invoke the generic environment or checks')

    monkeypatch.setattr(workflow.environments, '_command', no_command)
    monkeypatch.setattr(workflow, '_candidate_environment', no_command)

    async def stop_at_runtime(engine, run, owner):
        assert engine is workflow and run == rid
        exact = store.get(rid, task_key)
        assert exact['phase'] == 'sealed' and owner['consumer']['initial_resolution_repair'] == exact['initial_resolution_repair']
        raise StateConflict('Stop before the formal task continuation fixture boundary')

    monkeypatch.setattr(runtime, 'acquire', stop_at_runtime)
    if cut:
        put = store._put

        def interrupt(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == task_key and value.get('phase') == 'sealed':
                raise OSError('Initial repair task consumer interrupted before producer')

        with monkeypatch.context() as boundary:
            boundary.setattr(store, '_put', interrupt)
            with pytest.raises(OSError, match='task consumer interrupted'):
                await workflow._task(rid, task, base, plan, context)
        reserved = store.get(rid, task_key)
        key = reserved['initial_resolution_repair']
        assert reserved['phase'] == 'authoring' and store.get(rid, key + '/task-consumer') is None
        assert store.get(rid, key + '/execution-authorization')['after']['status'] == 'EXECUTION_AUTHORIZED'
        assert calls == ['implement']

    with pytest.raises(StateConflict, match='formal task continuation'):
        await workflow._task(rid, task, base, plan, context)
    saved = store.get(rid, task_key)
    key = saved['initial_resolution_repair']
    completed = store.get(rid, key + '/task-consumer')
    assert saved == completed['after'] and saved['phase'] == 'sealed'
    assert saved['previous_evidence'] == failed and saved['candidate']['id'] != prior.id
    assert candidates.record(prior) == failed_candidate and store.get(rid, permit_key) == permit
    assert candidates.record(CandidateRef.model_validate(saved['candidate']))['status'] == 'EXECUTION_AUTHORIZED'
    assert calls == (['implement'] if cut else ['implement', 'review'])
    assert not managed_calls and not saved.get('checks') and not saved.get('commit')
    assert store.task_origin_state(rid) == {**origin, 'budgets': {**origin['budgets'],
        task.id: {**origin['budgets'][task.id], 'round': origin['budgets'][task.id]['round'] + 1}}}

    async def no_agent(*args, **kwargs):
        pytest.fail('Known normal task consumer cannot dispatch again')
    def no_write(*args, **kwargs):
        pytest.fail('Known normal task consumer cannot overwrite state')
    with monkeypatch.context() as replay:
        replay.setattr(workflow.agent, 'invoke', no_agent)
        replay.setattr(store, '_put', no_write)
        with pytest.raises(StateConflict, match='formal task continuation'):
            await workflow._task(rid, task, base, plan, context)
    assert store.get(rid, task_key) == saved and store.get(rid, key + '/task-consumer') == completed
    store.checkpoint(rid, task_key, {**saved, 'workspace': failed['workspace']})
    with pytest.raises(StateConflict, match='afterimage'):
        await workflow._task(rid, task, base, plan, context)
    assert store.get(rid, task_key)['workspace'] == failed['workspace']
    assert calls == (['implement'] if cut else ['implement', 'review'])
