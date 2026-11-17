"""Atomic normal reviewed-consumer publication; acceptance stays separate."""
import asyncio

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict


async def test_reviewed_consumer_record_and_transaction_cuts_resume_once_then_missing_proof_refuses(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_task as task_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    put, produced = workflow.artifacts.put, []
    def after_registered(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_preparation_task_reviewed':
            produced.append((body, pointer))
            raise asyncio.CancelledError('Actual reviewed artifact registered before consumer publication')
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.artifacts, 'put', after_registered)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == len(calls) == 1
    body, pointer = produced[0]
    assert workflow.store.get(rid, operation) == body['before']
    assert workflow.store.get(rid, key + '/task-reviewed') is None
    budgets = workflow.store.task_origin_state(rid)
    async def no_call(*args, **kwargs):
        pytest.fail('Reviewed consumer recovery cannot repeat reviewer/checks/metadata')
    def no_put(*args, **kwargs):
        pytest.fail('Registered reviewed artifact must be consumed without rearchiving')
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    original_put, cuts = workflow.store._put, []
    def after_both(db, run, slot, value):
        result = original_put(db, run, slot, value)
        if slot == key + '/task-reviewed':
            assert value == pointer
            assert workflow.store.checkpoint_get_db(db, run, operation) == body['after']
            cuts.append(True)
            raise asyncio.CancelledError('Both reviewed consumer/producer writes before transaction commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_both)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True]
    assert workflow.store.get(rid, operation) == body['before']
    assert workflow.store.get(rid, key + '/task-reviewed') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    publish = task_owner.publish_reviewed
    def after_completed(*args):
        publish(*args)
        raise asyncio.CancelledError('Original reviewed producer committed before candidate gates')
    monkeypatch.setattr(task_owner, 'publish_reviewed', after_completed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, operation) == body['after']
    assert workflow.store.get(rid, key + '/task-reviewed') == pointer
    assert workflow.store.task_origin_state(rid) == budgets
    assert len(calls) == len(commands) == 1
    (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    with pytest.raises(StateConflict):
        task_owner.retained_tested(workflow, rid, ref)
    assert workflow.store.get(rid, operation) == body['after']
    assert workflow.store.get(rid, key + '/task-reviewed') == pointer


@pytest.mark.parametrize('damage', ['review_artifact', 'budget'])
async def test_reviewed_consumer_final_publication_preserves_changed_evidence_or_budget(tmp_path, monkeypatch, damage):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key, operation = PREFIX + ref.id, 'develop/task/T1'
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    put, produced, changes = workflow.artifacts.put, [], []
    def before_publish(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_preparation_task_reviewed':
            produced.append(body)
            if damage == 'review_artifact':
                review = body['review']['invocation']['artifact']
                path = workflow.artifacts.root / review['hash'][:2] / review['hash']
                path.unlink()
                changes.append(path)
            else:
                budget = workflow.store.get(rid, 'rounds/T1')
                budget['stalled'] = 47
                workflow.store.checkpoint(rid, 'rounds/T1', budget)
                changes.append(budget)
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.artifacts, 'put', before_publish)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == len(changes) == 1
    assert workflow.store.get(rid, operation) == produced[0]['before']
    assert workflow.store.get(rid, key + '/task-reviewed') is None
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    if damage == 'review_artifact':
        assert not changes[0].exists()
        assert workflow.store.get(rid, key + '/task-review') == produced[0]['review']
    else:
        assert workflow.store.get(rid, 'rounds/T1') == changes[0]
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(calls) == len(commands) == 1
