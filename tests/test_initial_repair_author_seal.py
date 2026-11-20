"""Fixed captured bytes can advance only the original stopped candidate seal."""
from copy import deepcopy

import pytest
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('boundary', [None, 'after_artifact', 'missing_artifact', 'after_candidate', 'origin',
    'completed_artifact_loss', 'completed_candidate_downgrade'])
async def test_initial_author_seal_is_fixed_and_resumes_without_recapture(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    artifacts = candidates.artifacts
    capture = candidate_initial_repair.capture_author_output(workflow, rid, record)
    before = deepcopy(candidates.record(ref))
    origins, calls = store.task_origin_state(rid), list(workflow.agent.calls)
    key = consumer['initial_resolution_repair'] + '/source-seal'
    cuts = []
    if boundary in {'after_artifact', 'missing_artifact', 'origin'}:
        put = artifacts.put

        def interrupted(value, kind='document'):
            pointer = put(value, kind)
            if kind == 'source_seal':
                cuts.append(pointer)
                if boundary == 'origin':
                    store.checkpoint(rid, 'rounds/seal-foreign', {'round': 7, 'stalled': 5})
                else:
                    raise OSError('After registered fixed seal before candidate publication')
            return pointer

        with monkeypatch.context() as fault:
            fault.setattr(artifacts, 'put', interrupted)
            with pytest.raises(StateConflict if boundary == 'origin' else OSError):
                candidate_initial_repair.seal_author_output(workflow, rid, record)
    elif boundary == 'after_candidate':
        put = store._put

        def interrupted(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == candidates._key(ref.id) and value.get('status') == 'AUTHOR_SEALED':
                cuts.append(True)
                raise OSError('After candidate seal before producer')

        with monkeypatch.context() as fault:
            fault.setattr(store, '_put', interrupted)
            with pytest.raises(OSError, match='candidate seal'):
                candidate_initial_repair.seal_author_output(workflow, rid, record)
    had_cut = boundary in {'after_artifact', 'missing_artifact', 'after_candidate', 'origin'}
    if had_cut:
        assert len(cuts) == 1 and candidates.record(ref) == before
        assert store.get(rid, key) is None and store.get(rid, key + '/input') is not None
        if boundary == 'missing_artifact':
            sha = cuts[0]['hash']
            (artifacts.root / sha[:2] / sha).unlink()

    def forbidden(*args, **kwargs):
        pytest.fail('Known captured output cannot be rearchived, reauthored or reinstalled')

    if had_cut:
        monkeypatch.setattr(artifacts, 'put', forbidden)
    monkeypatch.setattr(artifacts, 'put_stream', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put_stream', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    if boundary in {'missing_artifact', 'origin'}:
        with pytest.raises(StateConflict):
            candidate_initial_repair.seal_author_output(workflow, rid, record)
        assert candidates.record(ref) == before and store.get(rid, key) is None
        if boundary == 'origin':
            assert store.get(rid, 'rounds/seal-foreign') == {'round': 7, 'stalled': 5}
    else:
        updated = candidate_initial_repair.seal_author_output(workflow, rid, record)
        assert updated.model_copy(update={'seal': ref.seal}) == ref and updated.seal != ref.seal
        after = candidates.record(updated)
        assert after['status'] == 'AUTHOR_SEALED' and after['writer'] == before['writer']
        assert after['spec'] == before['spec'] and not after.get('execution_gate') and not after.get('acceptance')
        seal = candidates.verify_seal(updated, updated.seal)
        assert seal.entries == capture['entries'] and seal.cleanup == before['cleanup']
        if boundary == 'completed_artifact_loss':
            sha = updated.seal['hash']
            (artifacts.root / sha[:2] / sha).unlink()
        elif boundary == 'completed_candidate_downgrade':
            store.checkpoint(rid, candidates._key(updated.id), before)
        monkeypatch.setattr(artifacts, 'put', forbidden)
        monkeypatch.setattr(store, '_put', forbidden)
        if boundary in {'completed_artifact_loss', 'completed_candidate_downgrade'}:
            with pytest.raises(StateConflict):
                candidate_initial_repair.seal_author_output(workflow, rid, record)
            assert store.get(rid, candidates._key(updated.id)) == (
                before if boundary == 'completed_candidate_downgrade' else after)
        else:
            assert candidate_initial_repair.seal_author_output(workflow, rid, record) == updated
            assert candidates.record(updated) == after
            with pytest.raises(StateConflict, match='writer admission is not yet connected'):
                candidates.begin_write(updated, attempt='forbidden-extra-writer')
        assert store.task_origin_state(rid) == origins
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
