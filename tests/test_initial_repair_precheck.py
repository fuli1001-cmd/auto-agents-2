"""Existing source/scope precheck remains separate from execution permission."""
from pathlib import Path

import pytest
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.faults import PolicyViolation, StateConflict


@pytest.mark.parametrize('boundary', [None, 'outside', 'origin', 'artifact_loss'])
async def test_initial_repair_precheck_uses_normal_scope_and_guarded_original_source(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    key = consumer['initial_resolution_repair'] + '/precheck'
    if boundary == 'outside':
        Path(original.source, 'outside.txt').write_text('Preserve actual outside-scope bytes\n')
    if boundary == 'origin':
        put = candidates.artifacts.put
        hits = []

        def drift(value, kind='document'):
            pointer = put(value, kind)
            if kind == 'candidate_precheck':
                hits.append(pointer)
                store.checkpoint(rid, 'rounds/precheck-foreign', {'round': 9, 'stalled': 4})
            return pointer

        monkeypatch.setattr(candidates.artifacts, 'put', drift)
    if boundary in {'outside', 'origin'}:
        with pytest.raises(PolicyViolation if boundary == 'outside' else StateConflict):
            candidate_initial_repair.precheck_author_output(workflow, rid, record)
        assert store.get(rid, key) is None
        raw = store.get(rid, candidates._key(original.id))
        assert raw['status'] == 'AUTHOR_SEALED' and not raw.get('precheck')
        if boundary == 'outside':
            assert Path(original.source, 'outside.txt').read_text() == 'Preserve actual outside-scope bytes\n'
        else:
            assert len(hits) == 1
            assert store.get(rid, 'rounds/precheck-foreign') == {'round': 9, 'stalled': 4}
    else:
        pointer = candidate_initial_repair.precheck_author_output(workflow, rid, record)
        value = store.get(rid, key)
        ref = candidate_initial_repair.CandidateRef.model_validate(value['after']['ref'])
        after = candidates.record(ref)
        assert after == value['after'] and after['status'] == 'PRECHECKED'
        assert not after.get('execution_gate') and not after.get('acceptance')
        assert candidates.artifacts.json(pointer) == candidates.precheck_observation(ref)
        if boundary == 'artifact_loss':
            (candidates.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()

        def forbidden(*args, **kwargs):
            pytest.fail('A completed precheck cannot rewrite evidence, execute or authorize another writer')

        for component, method in ((store, '_put'), (workflow.artifacts, 'put'),
                (candidates.artifacts, 'put'), (workflow.agent, 'invoke'), (workflow.environments, '_command')):
            monkeypatch.setattr(component, method, forbidden)
        if boundary:
            with pytest.raises(StateConflict):
                candidate_initial_repair.precheck_author_output(workflow, rid, record)
        else:
            assert candidate_initial_repair.precheck_author_output(workflow, rid, record) == pointer
        assert candidates.record(ref) == after
        for operation in (lambda: candidates.execution_binding(ref, []),
                lambda: candidates.authorize_execution(ref), lambda: candidates.accept(ref, {}),
                lambda: candidates.retain_gate(ref, 'formal_checks', [], passed=True)):
            with pytest.raises(StateConflict, match='writer admission is not yet connected'):
                operation()
        assert store.task_origin_state(rid) == origins
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls


@pytest.mark.parametrize('boundary', ['after_candidate', 'protected_downgrade', 'producer_loss'])
async def test_initial_precheck_publication_and_completed_chain_are_not_reconstructed(tmp_path, monkeypatch, boundary):
    from copy import deepcopy

    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    ref = candidate_initial_repair.complete_author_result(workflow, rid, record).candidate_ref
    before = deepcopy(candidates.record(ref))
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    key = consumer['initial_resolution_repair'] + '/precheck'
    if boundary == 'after_candidate':
        put, hits = store._put, []

        def interrupted(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == candidates._key(ref.id) and value.get('status') == 'PRECHECKED':
                hits.append(True)
                raise OSError('After PRECHECKED before its immutable producer')

        with monkeypatch.context() as cut:
            cut.setattr(store, '_put', interrupted)
            with pytest.raises(OSError, match='PRECHECKED'):
                candidate_initial_repair.precheck_author_output(workflow, rid, record)
        assert hits == [True] and candidates.record(ref) == before and store.get(rid, key) is None

        def no_artifact(*args, **kwargs):
            pytest.fail('A registered precheck must not be produced again')

        monkeypatch.setattr(candidates.artifacts, 'put', no_artifact)
        pointer = candidate_initial_repair.precheck_author_output(workflow, rid, record)
        assert candidates.record(ref)['precheck'] == pointer and store.get(rid, key) is not None
    else:
        pointer = candidate_initial_repair.precheck_author_output(workflow, rid, record)
        if boundary == 'protected_downgrade':
            body = candidates.artifacts.json(pointer)
            assert body['protected_paths']
            fake = candidates.artifacts.put({**body, 'protected_paths': []}, 'candidate_precheck')
            store.checkpoint(rid, candidates._key(ref.id), {**candidates.record(ref), 'precheck': fake})
        else:
            from auto_agents_2.state_codec import put_wire_db
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                put_wire_db(db, rid, key, 'null')
        changed = deepcopy(candidates.record(ref))

        def forbidden(*args, **kwargs):
            pytest.fail('Completed precheck proof damage must reject before writes or calls')

        for component, method in ((store, '_put'), (candidates.artifacts, 'put'),
                (workflow.artifacts, 'put'), (workflow.agent, 'invoke')):
            monkeypatch.setattr(component, method, forbidden)
        with pytest.raises(StateConflict):
            candidate_initial_repair.precheck_author_output(workflow, rid, record)
        assert candidates.record(ref) == changed
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
    assert store.task_origin_state(rid) == origins


async def test_managed_script_response_completes_normal_author_and_precheck_without_second_process(tmp_path, monkeypatch):
    """Local synthetic CLI/legacy admission only, never installed qualification."""
    from test_initial_repair_response import controlled_cli_response

    from auto_agents_2.candidate_workspace import CandidateSpec
    workflow, rid, consumer, record, original = await controlled_cli_response(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    starts = [row for row in store.events(rid) if row['kind'] == 'agent.started']
    origins = store.task_origin_state(rid)

    async def forbidden(*args, **kwargs):
        pytest.fail('A complete managed response cannot start another process or model call')

    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    outcome = await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']),
        record['inputs']['base'], consumer['request'], initialization=consumer['baseline_initialization'])
    pointer = candidate_initial_repair.precheck_author_output(workflow, rid, record)
    ref = outcome.candidate_ref
    assert ref.model_copy(update={'seal': original.seal}) == original
    data = candidates.record(ref)
    assert data['status'] == 'PRECHECKED' and data['precheck'] == pointer
    assert not data.get('execution_gate') and not data.get('acceptance')
    proof = store.get(rid, consumer['initial_resolution_repair'] + '/quiescence')['proof']
    assert proof['mode'] == 'native_transport' and proof['provider_cleanup']['outcome'] == 'success'
    assert [row for row in store.events(rid) if row['kind'] == 'agent.started'] == starts
    assert store.task_origin_state(rid) == origins and store.get(rid, 'develop/task/T1') == consumer
