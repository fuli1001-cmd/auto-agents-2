"""A real protection verdict is retained; execution remains separately gated."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_protection as protection
from auto_agents_2 import candidate_initial_repair as repair
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('approved', [True, False])
async def test_initial_protection_publishes_real_verdict_and_exact_candidate_atomically(tmp_path, monkeypatch, approved):
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    repair.precheck_author_output(workflow, rid, record)
    before = deepcopy(store.get(rid, candidates._key(original.id)))
    ref = CandidateRef.model_validate(before['ref'])
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    respond = workflow.agent._respond

    async def verdict(stage, context, schema, work, run, operation, fresh=False):
        if stage == 'review':
            workflow.agent.calls.append((stage, fresh))
            return schema.model_validate(authority_review(context, approved=approved).model_dump())
        return await respond(stage, context, schema, work, run, operation, fresh)

    monkeypatch.setattr(workflow.agent, '_respond', verdict)
    result = await protection.publish(workflow, rid, record)
    key = consumer['initial_resolution_repair'] + '/protection/publication'
    assert result['before'] == before and result['body']['approved'] is approved
    after = candidates.record(ref)
    assert after == result['after'] and after['status'] == 'PRECHECKED'
    assert after['protection_observation'] == result['artifact']
    assert candidates.artifacts.json(result['artifact']) == result['body']
    if approved:
        assert after['gates']['protection'] == result['artifact']
    else:
        assert 'protection' not in after.get('gates', {}) and after.get('gates') == before.get('gates')
    assert not after.get('execution_gate') and not after.get('acceptance')
    assert store.get(rid, key) == result
    assert workflow.agent.calls[:len(calls)] == calls and len(workflow.agent.calls) == len(calls) + 1
    calls = list(workflow.agent.calls)

    def forbidden(*args, **kwargs):
        pytest.fail('Completed verdict publication cannot call or archive or write again')

    for component, method in ((store, '_put'), (workflow.agent, 'invoke'),
            (workflow.artifacts, 'put'), (candidates.artifacts, 'put')):
        monkeypatch.setattr(component, method, forbidden)
    assert await protection.publish(workflow, rid, record) == result
    assert candidates.record(ref) == after and workflow.agent.calls == calls
    assert store.task_origin_state(rid) == origins and store.get(rid, 'develop/task/T1') == consumer
    with pytest.raises(StateConflict, match='writer admission is not yet connected'):
        candidates.authorize_execution(ref)


@pytest.mark.parametrize('boundary', ['after_candidate', 'origin', 'review_loss', 'completed_review_loss'])
async def test_initial_protection_publication_keeps_real_evidence_and_rolls_back(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    await protection.observe(workflow, rid, record)
    store, candidates = workflow.store, workflow.authoring.candidates
    key = consumer['initial_resolution_repair'] + '/protection'
    before = deepcopy(store.get(rid, candidates._key(original.id)))
    ref = CandidateRef.model_validate(before['ref'])
    observed = store.get(rid, key + '/result')
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    hits = []

    async def no_review(*args, **kwargs):
        pytest.fail('Publication and recovery must consume the original review')

    monkeypatch.setattr(workflow.agent, 'invoke', no_review)
    if boundary == 'after_candidate':
        put = store._put

        def interrupted(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == candidates._key(ref.id) and value.get('protection_observation'):
                hits.append(True)
                raise OSError('After candidate protection before producer')

        with monkeypatch.context() as cut:
            cut.setattr(store, '_put', interrupted)
            with pytest.raises(OSError, match='candidate protection'):
                await protection.publish(workflow, rid, record)
        assert hits == [True] and candidates.record(ref) == before
        assert store.get(rid, key + '/publication') is None

        def no_archive(*args, **kwargs):
            pytest.fail('Known protection object must not be archived again')

        monkeypatch.setattr(candidates.artifacts, 'put', no_archive)
        published = await protection.publish(workflow, rid, record)
        assert candidates.record(ref) == published['after']
    elif boundary in {'origin', 'review_loss'}:
        put = candidates.artifacts.put

        def drift(value, kind='document'):
            pointer = put(value, kind)
            if kind == 'candidate_protection_review':
                hits.append(pointer)
                if boundary == 'origin':
                    store.checkpoint(rid, 'rounds/protection-publish-foreign', {'round': 7, 'stalled': 4})
                else:
                    sha = observed['invocation']['artifact']['hash']
                    (workflow.artifacts.root / sha[:2] / sha).unlink()
            return pointer

        monkeypatch.setattr(candidates.artifacts, 'put', drift)
        with pytest.raises(StateConflict):
            await protection.publish(workflow, rid, record)
        assert len(hits) == 1 and candidates.record(ref) == before
        assert store.get(rid, key + '/publication') is None
        if boundary == 'origin':
            assert store.get(rid, 'rounds/protection-publish-foreign') == {'round': 7, 'stalled': 4}
    else:
        published = await protection.publish(workflow, rid, record)
        sha = observed['invocation']['artifact']['hash']
        (workflow.artifacts.root / sha[:2] / sha).unlink()

        def forbidden(*args, **kwargs):
            pytest.fail('Completed publication must not regenerate evidence or state')

        for component, method in ((store, '_put'), (candidates.artifacts, 'put'), (workflow.artifacts, 'put')):
            monkeypatch.setattr(component, method, forbidden)
        with pytest.raises(StateConflict):
            await protection.publish(workflow, rid, record)
        assert candidates.record(ref) == published['after']
        assert store.get(rid, key + '/publication') == published
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
    if boundary != 'origin':
        assert store.task_origin_state(rid) == origins


async def test_actual_author_recovery_request_cannot_dispatch_protection_or_approve_itself(tmp_path, monkeypatch):
    from auto_agents_2.models import RecoveryRequest
    request = RecoveryRequest(reason='Fixture asks for source-bound controller reassessment',
        suggested_action='recheck', evidence_refs=[])
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch, recovery_request=request)
    store, candidates = workflow.store, workflow.authoring.candidates
    repair.precheck_author_output(workflow, rid, record)
    before = deepcopy(store.get(rid, candidates._key(original.id)))
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    assert store.get(rid, record['authoring_key'])['metadata']['recovery_request'] == request.model_dump()

    async def forbidden(*args, **kwargs):
        pytest.fail('Author recovery suggestions cannot authorize another call or gate')

    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='normal recovery handover'):
        await protection.publish(workflow, rid, record)
    key = consumer['initial_resolution_repair'] + '/protection'
    assert store.get(rid, key + '/input') is None and store.get(rid, key + '/launch') is None
    assert store.get(rid, key + '/publication') is None
    assert store.get(rid, candidates._key(original.id)) == before and workflow.agent.calls == calls
    assert store.task_origin_state(rid) == origins and store.get(rid, 'develop/task/T1') == consumer
