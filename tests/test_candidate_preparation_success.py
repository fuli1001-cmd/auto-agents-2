"""Normal task acceptance and one progress observation share the final transaction."""
import asyncio
from copy import deepcopy

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


async def test_normal_preparation_publishes_task_and_progress_once_before_integration(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_success as success
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    original_candidate = deepcopy(workflow.authoring.candidates.record(ref))
    origins = workflow.store.task_origin_state(rid)
    head, index = git(workflow.project, 'rev-parse', 'HEAD'), (workflow.project / '.git/index').read_bytes()
    complete, observed = success.complete, []
    def after_terminal(*args):
        value = complete(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual atomic task/progress success, before integration')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(success, 'complete', after_terminal)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == len(commands) == 1
    saved = workflow.store.get(rid, 'develop/task/T1')
    result = workflow.store.get(rid, key + '/task-success')
    inputs = workflow.store.get(rid, key + '/task-success-input')
    assert saved == result['consumer'] and saved['phase'] == 'accepted' and saved['commit'] == observed[0]
    assert workflow.store.get(rid, 'task_state/T1') == result['state']
    assert result['state']['implementation'] == 'accepted' and result['state']['evidence'] == 'valid'
    receipt = 'automation/observations/T1/' + digest(inputs['token'])
    assert workflow.store.get(rid, receipt) == result['progress']
    assert workflow.store.get(rid, 'automation/progress/T1')['observations'] == 1

    assert workflow.store.get(rid, 'rounds/T1')['round'] == origins['budgets']['T1']['round'] == 1
    assert workflow.store.get(rid, 'develop/done', []) == []
    candidate = workflow.authoring.candidates.record(ref)
    assert candidate['writer'] == original_candidate['writer'] and candidate['author_seal'] == original_candidate['author_seal']
    assert candidate['ref'] == original_candidate['ref'] and candidate['spec'] == original_candidate['spec']
    assert git(workflow.project, 'rev-parse', 'HEAD') == head and (workflow.project / '.git/index').read_bytes() == index
    def no_work(*args, **kwargs):
        pytest.fail('Completed task consumption cannot repeat author/check/review/accept/commit/progress publication')
    for name in ('_invoke', '_checks', '_task_progress'):
        monkeypatch.setattr(workflow, name, no_work)
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', no_work)
    monkeypatch.setattr(workflow.workspaces, 'accept_candidate', no_work)
    monkeypatch.setattr(workflow.artifacts, 'put', no_work)
    monkeypatch.setattr(workflow.store, '_put', no_work)
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert await workflow._task(rid, plan.tasks[0], saved['base'], plan, context) == observed[0]
    assert workflow.store.get(rid, receipt) == result['progress']
    assert workflow.store.get(rid, 'automation/progress/T1')['observations'] == 1


async def test_task_success_transaction_rolls_back_then_replays_exact_completed_proofs(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_success as success
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    put, cuts = workflow.store._put, []
    def after_result(db, run, slot, body):
        result = put(db, run, slot, body)
        if slot == key + '/task-success':
            assert workflow.store.checkpoint_get_db(db, run, 'develop/task/T1') == body['consumer']
            assert workflow.store.checkpoint_get_db(db, run, 'task_state/T1') == body['state']
            cuts.append(deepcopy(body))
            raise asyncio.CancelledError('Actual normal consumer/state/result writes before transaction commit')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.store, '_put', after_result)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(cuts) == len(calls) == len(commands) == 1
    inputs = workflow.store.get(rid, key + '/task-success-input')
    receipt_key = 'automation/observations/T1/' + digest(inputs['token'])
    assert workflow.store.get(rid, key + '/task-success') is None
    assert workflow.store.get(rid, 'develop/task/T1') == inputs['consumer']
    assert workflow.store.get(rid, 'task_state/T1') == inputs['state']
    assert workflow.store.get(rid, 'rounds/T1') == inputs['budget']
    assert workflow.store.get(rid, 'automation/progress/T1') == inputs['prior']
    assert workflow.store.get(rid, receipt_key) is None
    def no_work(*args, **kwargs):
        pytest.fail('Task terminal recovery must not repeat completed model/check/accept/private Git work')
    monkeypatch.setattr(workflow.store, '_put', put)
    for component, name in ((workflow, '_invoke'), (workflow, '_checks'), (workflow, '_task_progress'),
            (workflow.authoring.candidates, 'accept'), (workflow.workspaces, 'accept_candidate'),
            (workflow.artifacts, 'put')):
        monkeypatch.setattr(component, name, no_work)
    complete, completed = success.complete, []
    def after_completed(*args):
        value = complete(*args)
        completed.append(value)
        raise asyncio.CancelledError('Reconciled atomic task/progress terminal before integration')
    monkeypatch.setattr(success, 'complete', after_completed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert completed == [cuts[0]['consumer']['commit']]
    assert workflow.store.get(rid, key + '/task-success') == cuts[0]
    assert workflow.store.get(rid, receipt_key) == cuts[0]['progress']
    assert workflow.store.get(rid, 'automation/progress/T1')['observations'] == 1
    saved = workflow.store.get(rid, 'develop/task/T1')
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    get_db, read = workflow.store.checkpoint_get_db, workflow.artifacts.read
    review_artifact = workflow.store.get(rid, key + '/task-review')['invocation']['artifact']
    for damage in ('missing_progress', 'foreign_progress', 'budget', 'state', 'producer', 'review_artifact'):
        with monkeypatch.context() as fault:
            def changed(db, run, name, *args, **kwargs):
                value = get_db(db, run, name, *args, **kwargs)
                if run != rid:
                    return value
                if name == receipt_key and damage == 'missing_progress':
                    return None
                if name == receipt_key and damage == 'foreign_progress':
                    return {**value, 'token': ['foreign-observation']}
                if name == 'rounds/T1' and damage == 'budget':
                    return {**value, 'stalled': 47}
                if name == 'task_state/T1' and damage == 'state':
                    return {**value, 'evidence': 'stale'}
                if name == key + '/task-success' and damage == 'producer':
                    return None
                return value
            def unavailable(pointer):
                if damage == 'review_artifact' and pointer == review_artifact:
                    raise OSError('Original implementation review evidence unavailable')
                return read(pointer)
            fault.setattr(workflow.store, 'checkpoint_get_db', changed)
            fault.setattr(workflow.artifacts, 'read', unavailable)
            fault.setattr(workflow.store, '_put', no_work)
            try:
                with pytest.raises(StateConflict):
                    success.require_completed(workflow, rid, plan.tasks[0], plan, saved, context)
            except BaseException as exc:
                raise AssertionError('Completed task proof target: ' + damage) from exc
    assert workflow.store.get(rid, key + '/task-success') == cuts[0]
    assert workflow.store.get(rid, receipt_key) == cuts[0]['progress']
    assert len(calls) == len(commands) == 1
