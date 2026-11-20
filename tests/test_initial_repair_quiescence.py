"""Managed stopped-writer facts advance no source seal, gate or task consumer."""
from copy import deepcopy

import pytest
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('boundary', [None, 'after_candidate', 'origin', 'artifact_loss', 'status_downgrade'])
async def test_initial_author_quiescence_is_atomic_replayable_and_evidence_bound(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    before = deepcopy(candidates.record(ref))
    calls = list(workflow.agent.calls)
    origins = store.task_origin_state(rid)
    key = consumer['initial_resolution_repair'] + '/quiescence'
    if boundary == 'after_candidate':
        put, cuts = store._put, []

        def interrupted(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == candidates._key(ref.id) and value.get('status') == 'QUIESCENT':
                cuts.append(True)
                raise OSError('After controlled QUIESCENT before independent producer')

        with monkeypatch.context() as fault:
            fault.setattr(store, '_put', interrupted)
            with pytest.raises(OSError, match='controlled QUIESCENT'):
                candidate_initial_repair.quiesce_author(workflow, rid, record)
        assert cuts == [True] and candidates.record(ref) == before
        assert store.get(rid, key) is None
    if boundary == 'origin':
        read = candidate_initial_repair.require_author_response
        seen = []

        def changed_after_read(*args, **kwargs):
            value = read(*args, **kwargs)
            if not seen:
                seen.append(True)
                store.checkpoint(rid, 'rounds/new-origin', {'round': 9, 'stalled': 7})
            return value

        monkeypatch.setattr(candidate_initial_repair, 'require_author_response', changed_after_read)
        with pytest.raises(StateConflict):
            candidate_initial_repair.quiesce_author(workflow, rid, record)
        assert seen == [True] and candidates.record(ref) == before and store.get(rid, key) is None
        assert store.get(rid, 'rounds/new-origin') == {'round': 9, 'stalled': 7}
        assert workflow.agent.calls == calls
        return
    value = candidate_initial_repair.quiesce_author(workflow, rid, record)
    after = candidates.record(ref)
    assert after == value['after'] and value['before'] == before
    assert after['status'] == 'QUIESCENT' and after['writer']['status'] == 'cleaned'
    assert after['cleanup'] == value['proof']['cleanup']
    assert after['ref'] == ref.model_dump() and not after.get('author_seal') and not after.get('acceptance')
    if boundary == 'artifact_loss':
        sha = value['proof']['proposal']['invocation']['artifact']['hash']
        (workflow.artifacts.root / sha[:2] / sha).unlink()
    elif boundary == 'status_downgrade':
        store.checkpoint(rid, candidates._key(ref.id), before)

    def forbidden(*args, **kwargs):
        pytest.fail('Completed quiescence cannot rewrite state, archive, seal, dispatch or reinstall')

    monkeypatch.setattr(store, '_put', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    if boundary in {'artifact_loss', 'status_downgrade'}:
        with pytest.raises(StateConflict):
            candidate_initial_repair.quiesce_author(workflow, rid, record)
        assert candidates.record(ref) == (before if boundary == 'status_downgrade' else after)
    else:
        assert candidate_initial_repair.quiesce_author(workflow, rid, record) == value
        assert candidates.record(ref) == after
        with pytest.raises(StateConflict, match='writer admission is not yet connected'):
            candidates.seal_author(ref)
    assert store.get(rid, key) == value
    assert store.get(rid, 'develop/task/T1') == consumer
    assert store.task_origin_state(rid) == origins
    assert workflow.agent.calls == calls
