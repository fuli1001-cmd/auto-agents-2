"""Initial repair execution authority is separate from review and invocation."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_execution as execution
from auto_agents_2 import candidate_initial_protection as protection
from auto_agents_2 import candidate_initial_repair as repair
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('branch', ['protected', 'no_protected_delta', 'rejected'])
async def test_exact_initial_repair_authorization_does_not_dispatch_or_change_task(tmp_path, monkeypatch, branch):
    workflow, rid, consumer, record, original = await written(
        tmp_path, monkeypatch, protected_fixture=branch != 'no_protected_delta')
    store, candidates = workflow.store, workflow.authoring.candidates
    repair.precheck_author_output(workflow, rid, record)
    before = store.get(rid, candidates._key(original.id))
    ref = CandidateRef.model_validate(before['ref'])
    origin, calls = store.task_origin_state(rid), list(workflow.agent.calls)
    key = consumer['initial_resolution_repair']
    if branch != 'no_protected_delta':
        with pytest.raises(StateConflict, match='independently approved'):
            execution.authorize(workflow, rid, record)
        assert store.get(rid, key + '/execution-authorization/input') is None
        assert workflow.agent.calls == calls

        async def verdict(stage, context, schema, *args, **kwargs):
            assert stage == 'review'
            workflow.agent.calls.append((stage, False))
            return schema.model_validate(authority_review(context, approved=branch != 'rejected').model_dump())

        monkeypatch.setattr(workflow.agent, '_respond', verdict)
        review = await protection.publish(workflow, rid, record)
        assert review['after']['status'] == 'PRECHECKED' and not review['after'].get('execution_gate')
    else:
        assert not candidates.artifacts.json(before['precheck'])['protected_paths']
        review = None

    async def no_call(*args, **kwargs):
        pytest.fail('Execution authorization cannot dispatch a provider or spawn a subprocess')

    for obj, method in ((workflow.agent, 'invoke'), (workflow.environments, '_command')):
        monkeypatch.setattr(obj, method, no_call)
    if branch == 'rejected':
        with pytest.raises(StateConflict, match='independently approved'):
            execution.authorize(workflow, rid, record)
        assert store.get(rid, key + '/execution-authorization') is None and candidates.record(ref) == review['after']
    else:
        pointer = execution.authorize(workflow, rid, record)
        after = candidates.record(ref)
        body = candidates.artifacts.json(pointer)
        assert after['status'] == 'EXECUTION_AUTHORIZED' and after['execution_gate'] == pointer
        assert not after.get('acceptance')
        assert body['protection'] == (review['artifact'] if review else None)
        assert body['seal'] == ref.seal and body['precheck'] == before['precheck']
        assert store.get(rid, key + '/execution-authorization')['after'] == after
        if review is None:
            assert workflow.agent.calls == calls and store.get(rid, key + '/protection/input') is None

        def no_write(*args, **kwargs):
            pytest.fail('Completed authorization may only reconsume exact evidence')

        for obj, method in ((store, '_put'), (workflow.artifacts, 'put'), (candidates.artifacts, 'put')):
            monkeypatch.setattr(obj, method, no_write)
        assert execution.authorize(workflow, rid, record) == pointer
        if review is not None:
            assert await protection.publish(workflow, rid, record) == review
        with pytest.raises(StateConflict, match='writer admission is not yet connected'):
            candidates.execution_binding(ref, [])
    assert store.get(rid, 'develop/task/T1') == consumer and store.task_origin_state(rid) == origin


@pytest.mark.parametrize('boundary', ['after_candidate', 'budget', 'completed_gate_loss'])
async def test_initial_repair_execution_cas_preserves_failure_and_completed_evidence(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch, protected_fixture=False)
    store, candidates = workflow.store, workflow.authoring.candidates
    repair.precheck_author_output(workflow, rid, record)
    before = deepcopy(store.get(rid, candidates._key(original.id)))
    ref = CandidateRef.model_validate(before['ref'])
    key = consumer['initial_resolution_repair'] + '/execution-authorization'
    origins, calls = store.task_origin_state(rid), list(workflow.agent.calls)

    async def no_call(*args, **kwargs):
        pytest.fail('Recovery of execution authorization cannot call providers or subprocesses')

    for obj, method in ((workflow.agent, 'invoke'), (workflow.environments, '_command')):
        monkeypatch.setattr(obj, method, no_call)
    if boundary == 'after_candidate':
        put = store._put
        def cut(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == candidates._key(ref.id) and value['status'] == 'EXECUTION_AUTHORIZED':
                raise OSError('Interrupted after candidate, before authorization producer')
        with monkeypatch.context() as patch:
            patch.setattr(store, '_put', cut)
            with pytest.raises(OSError, match='Interrupted after candidate'):
                execution.authorize(workflow, rid, record)
        assert candidates.record(ref) == before and store.get(rid, key) is None
        def no_artifact(*args, **kwargs):
            pytest.fail('Already registered authorization must not be archived again')
        monkeypatch.setattr(candidates.artifacts, 'put', no_artifact)
        pointer = execution.authorize(workflow, rid, record)
        assert candidates.record(ref)['execution_gate'] == pointer
    elif boundary == 'budget':
        put = candidates.artifacts.put
        def drift(value, kind='document'):
            pointer = put(value, kind)
            if kind == execution.KIND:
                store.checkpoint(rid, 'rounds/foreign-execution-authorization', {'round': 9, 'stalled': 7})
            return pointer
        monkeypatch.setattr(candidates.artifacts, 'put', drift)
        with pytest.raises(StateConflict):
            execution.authorize(workflow, rid, record)
        assert candidates.record(ref) == before and store.get(rid, key) is None
        assert store.get(rid, 'rounds/foreign-execution-authorization') == {'round': 9, 'stalled': 7}
    else:
        pointer = execution.authorize(workflow, rid, record)
        after = candidates.record(ref)
        (candidates.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
        with pytest.raises(StateConflict):
            execution.authorize(workflow, rid, record)
        assert candidates.record(ref) == after and store.get(rid, key)['after'] == after
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
    if boundary != 'budget':
        assert store.task_origin_state(rid) == origins
