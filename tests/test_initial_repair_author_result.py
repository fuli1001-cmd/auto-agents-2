"""The normal shared author consumer finishes one already reserved real edit."""
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.models import Change, ImplementationResult


@pytest.mark.parametrize('resume', [False, True])
async def test_normal_initial_repair_author_finishes_and_replays_without_another_call(tmp_path, monkeypatch, resume):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = candidate_initial_repair.reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    store, candidates = workflow.store, workflow.authoring.candidates
    record = store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    spec = CandidateSpec.model_validate(record['spec'])
    origins = store.task_origin_state(rid)
    previous_calls = list(workflow.agent.calls)
    old = CandidateRef.model_validate(saved['candidate'])
    old_bytes = Path(old.source, 'calc.py').read_bytes()
    text = Path(ref.source, 'calc.py').read_text()
    respond = workflow.agent._respond

    async def edit(stage, context, schema, work, run, operation, fresh=False):
        if stage == 'implement':
            workflow.agent.calls.append((stage, fresh))
            assert Path(work) == Path(ref.source)
            return ImplementationResult(summary='One actual scoped initial repair', changes=[
                Change(path='calc.py', content='# normal typed completion\n' + text)])
        return await respond(stage, context, schema, work, run, operation, fresh)

    monkeypatch.setattr(workflow.agent, '_respond', edit)

    async def generate():
        return await workflow.authoring.generate(spec, base, consumer['request'],
            initialization=consumer['baseline_initialization'])

    def forbidden(*args, **kwargs):
        pytest.fail('Completed normal author result must not call, archive, create or publish again')

    if resume:
        with monkeypatch.context() as cut:
            def interrupted(*args, **kwargs):
                raise OSError('Returned author before typed completion')
            cut.setattr(candidate_initial_repair, 'complete_author_result', interrupted)
            with pytest.raises(OSError, match='Returned author'):
                await generate()
        assert candidates.record(ref)['status'] == 'WRITING'
        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    outcome = await generate()
    updated = outcome.candidate_ref
    assert updated.model_copy(update={'seal': ref.seal}) == ref
    assert Path(updated.source, 'calc.py').read_text() == '# normal typed completion\n' + text
    assert Path(old.source, 'calc.py').read_bytes() == old_bytes
    assert candidates.record(updated)['status'] == 'AUTHOR_SEALED'
    assert store.get(rid, record['authoring_key']) == store.get(
        rid, consumer['initial_resolution_repair'] + '/author-result')['after']
    assert store.task_origin_state(rid) == origins and store.get(rid, 'develop/task/T1') == consumer
    calls = list(workflow.agent.calls)
    before = deepcopy(candidates.record(updated))
    for component, method in ((workflow.agent, 'invoke'), (store, '_put'),
            (workflow.artifacts, 'put'), (workflow.artifacts, 'put_stream'),
            (candidates.artifacts, 'put'), (candidates.artifacts, 'put_stream'), (candidates, 'create')):
        monkeypatch.setattr(component, method, forbidden)
    assert await generate() == outcome
    assert candidates.record(updated) == before and workflow.agent.calls == calls
    assert calls[:len(previous_calls)] == previous_calls
    assert sum(stage == 'implement' for stage, _ in calls[len(previous_calls):]) == 1
    assert store.task_origin_state(rid) == origins and store.get(rid, 'develop/task/T1') == consumer


@pytest.mark.parametrize('boundary', ['after_journal', 'origin', 'response_loss', 'producer_loss'])
async def test_initial_author_consumer_publication_preserves_original_proof_and_cas(tmp_path, monkeypatch, boundary):
    from test_initial_repair_response import written

    from auto_agents_2.faults import StateConflict
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    spec = CandidateSpec.model_validate(record['spec'])
    key = consumer['initial_resolution_repair'] + '/author-result'
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)

    async def generate():
        return await workflow.authoring.generate(spec, record['inputs']['base'], consumer['request'],
            initialization=consumer['baseline_initialization'])

    def forbidden(*args, **kwargs):
        pytest.fail('Retained author completion cannot call or recapture again')

    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    hits = []
    if boundary == 'after_journal':
        put = store._put

        def interrupted(db, run, slot, value):
            put(db, run, slot, value)
            if run == rid and slot == record['authoring_key'] and value.get('status') == 'sealed':
                hits.append(True)
                raise OSError('After author journal before immutable result')

        with monkeypatch.context() as cut:
            cut.setattr(store, '_put', interrupted)
            with pytest.raises(OSError, match='author journal'):
                await generate()
        assert hits == [True] and store.get(rid, key) is None
        assert store.get(rid, record['authoring_key'])['status'] == 'dispatched'
        for artifacts in (workflow.artifacts, candidates.artifacts):
            monkeypatch.setattr(artifacts, 'put', forbidden)
            monkeypatch.setattr(artifacts, 'put_stream', forbidden)
        outcome = await generate()
        assert store.get(rid, record['authoring_key'])['candidate'] == outcome.candidate_ref.model_dump()
    elif boundary == 'origin':
        original = candidate_initial_repair._author_result_value

        def changed_after_read(*args, **kwargs):
            value = original(*args, **kwargs)
            if not hits:
                hits.append(True)
                store.checkpoint(rid, 'rounds/consumer-foreign', {'round': 9, 'stalled': 6})
            return value

        monkeypatch.setattr(candidate_initial_repair, '_author_result_value', changed_after_read)
        with pytest.raises(StateConflict):
            await generate()
        assert hits == [True] and store.get(rid, key) is None
        assert store.get(rid, record['authoring_key'])['status'] == 'dispatched'
        assert store.get(rid, 'rounds/consumer-foreign') == {'round': 9, 'stalled': 6}
    else:
        await generate()
        if boundary == 'response_loss':
            sha = store.get(rid, 'invocation/' + spec.operation + '/workspace/' + str(spec.generation))['artifact']['hash']
            (workflow.artifacts.root / sha[:2] / sha).unlink()
        else:
            from auto_agents_2.state_codec import put_wire_db
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                put_wire_db(db, rid, key, 'null')
        snapshot = deepcopy(store.get(rid, record['authoring_key']))
        for artifacts in (workflow.artifacts, candidates.artifacts):
            monkeypatch.setattr(artifacts, 'put', forbidden)
            monkeypatch.setattr(artifacts, 'put_stream', forbidden)
        monkeypatch.setattr(store, '_put', forbidden)
        with pytest.raises(StateConflict):
            await generate()
        assert store.get(rid, record['authoring_key']) == snapshot
    assert store.get(rid, 'develop/task/T1') == consumer and workflow.agent.calls == calls
    if boundary != 'origin':
        assert store.task_origin_state(rid) == origins


async def test_deleted_writer_cannot_reissue_lease_from_coherently_reset_mutable_preimages(tmp_path, monkeypatch):
    import json

    from test_initial_repair_response import written

    from auto_agents_2.faults import StateConflict
    from auto_agents_2.state_codec import put_wire_db
    workflow, rid, consumer, record, ref = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    first = store.get(rid, consumer['initial_resolution_repair'] + '/writer-reservation')
    assert first['candidate'] == ref.model_dump()
    original = workflow.artifacts.json(ref.seal)
    Path(ref.source, 'calc.py').write_bytes(workflow.artifacts.bytes(original['entries']['calc.py']['object']))
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        put_wire_db(db, rid, 'candidate-initial-repair-writer/' + ref.id, 'null')
        put_wire_db(db, rid, candidates._key(ref.id), json.dumps(record['candidate_record']))
        put_wire_db(db, rid, record['authoring_key'], json.dumps(record['authoring']))
    before = deepcopy(store.get(rid, candidates._key(ref.id)))
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)

    def forbidden(*args, **kwargs):
        pytest.fail('Independent first-writer proof must reject before a new lease, archive or call')

    monkeypatch.setattr(store, '_put', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='original writer record is missing'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), record['inputs']['base'],
            consumer['request'], initialization=consumer['baseline_initialization'])
    assert store.get(rid, candidates._key(ref.id)) == before
    assert store.get(rid, consumer['initial_resolution_repair'] + '/writer-reservation') == first
    assert store.get(rid, record['authoring_key']) == record['authoring']
    assert store.task_origin_state(rid) == origins and workflow.agent.calls == calls
