"""Consume an existing real repair reservation through the shared author bridge.

These tests stop before any model response or native process, not qualification
or completed repair/environment evidence.
"""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ImplementationMetadata


@pytest.mark.parametrize('boundary', ['call_interrupted', 'initialization', 'await', 'journal_publication', 'initialization_lost'])
async def test_shared_initial_repair_author_bridge_preserves_input_and_single_call(tmp_path, monkeypatch, boundary):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = candidate_initial_repair.reserve_author(
        workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    candidates = workflow.authoring.candidates
    ref = CandidateRef.model_validate(record['candidate'])
    original = CandidateRef.model_validate(saved['candidate'])
    old_source = candidates.record(original)
    spec = CandidateSpec.model_validate(record['spec'])
    initialization = deepcopy(consumer['baseline_initialization'])
    command_permit = workflow.store.get(rid, saved['recovery_permit'])
    hits = []

    async def before_response(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        if boundary in {'initialization', 'await', 'initialization_lost'}:
            pytest.fail('Drift must reject before the actual agent call')
        assert stage == 'implement' and schema is ImplementationMetadata and fresh
        assert run == rid and Path(workspace) == Path(ref.source)
        assert access.candidate == ref and access.input_seal == ref.seal
        assert operation == spec.operation + '/workspace/' + str(spec.generation)
        assert context['task']['id'] == spec.task
        hits.append(access)
        raise asyncio.CancelledError('At the real agent boundary before a response or source edit')

    def forbidden(*args, **kwargs):
        pytest.fail('Reserved source cannot be recreated, recaptured or reinstalled')

    monkeypatch.setattr(workflow.agent, 'invoke', before_response)
    monkeypatch.setattr(candidates, 'create', forbidden)
    monkeypatch.setattr(candidate_initial_repair, 'prepare', forbidden)
    monkeypatch.setattr(candidate_initial_repair, 'materialize', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    if boundary == 'initialization':
        initialization['root_mode'] ^= 0o100
    elif boundary in {'await', 'initialization_lost'}:
        storage = workflow._storage_boundary

        async def external_change(*args, **kwargs):
            await storage(*args, **kwargs)
            if boundary == 'await':
                workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
            else:
                sha = record['initialization']['hash']
                (workflow.artifacts.root / sha[:2] / sha).unlink()

        monkeypatch.setattr(workflow, '_storage_boundary', external_change)

    async def generate():
        return await workflow.authoring.generate(spec, base, consumer['request'], initialization=initialization)

    if boundary == 'initialization':
        with pytest.raises(StateConflict, match='initialization/producer'):
            await generate()
        assert candidates.record(ref) == record['candidate_record']
        assert workflow.store.get(rid, record['authoring_key']) == record['authoring']
        assert workflow.store.get(rid, 'candidate-initial-repair-writer/' + ref.id) is None
    elif boundary in {'await', 'initialization_lost'}:
        with pytest.raises(StateConflict):
            await generate()
        if boundary == 'await':
            assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}
        else:
            sha = record['initialization']['hash']
            assert not (workflow.artifacts.root / sha[:2] / sha).exists()
    else:
        if boundary == 'journal_publication':
            put, cuts = workflow.store._put, []

            def after_journal(db, run, key, value):
                put(db, run, key, value)
                if run == rid and key == record['authoring_key'] and value.get('status') == 'dispatched':
                    cuts.append(True)
                    raise OSError('After actual dispatched journal write inside lease transaction')

            with monkeypatch.context() as cut:
                cut.setattr(workflow.store, '_put', after_journal)
                with pytest.raises(OSError, match='actual dispatched journal'):
                    await generate()
            assert cuts == [True] and not hits
            assert candidates.record(ref) == record['candidate_record']
            assert workflow.store.get(rid, record['authoring_key']) == record['authoring']
            assert workflow.store.get(rid, 'candidate-initial-repair-writer/' + ref.id) is None
        with pytest.raises(asyncio.CancelledError):
            await generate()
        assert len(hits) == 1
        before = candidates.record(ref)
        writer_key = 'candidate-initial-repair-writer/' + ref.id
        writer = workflow.store.get(rid, writer_key)
        assert writer['phase'] == 'call_reserved' and before['status'] == 'WRITING'
        assert workflow.store.get(rid, record['authoring_key']) == {
            **record['authoring'], 'status': 'dispatched', 'access': hits[0].model_dump()}
        with pytest.raises(StateConflict, match='already reserved'):
            await generate()
        assert len(hits) == 1 and candidates.record(ref) == before
        assert workflow.store.get(rid, writer_key) == writer
    assert candidates.record(original) == old_source
    candidates.verify_seal(original, original.seal)
    candidates.verify_seal(ref, ref.seal)
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, saved['recovery_permit']) == command_permit
    assert workflow.store.get(rid, 'develop/task/T1') == consumer
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
    assert not list((workflow.store.root / 'processes').glob('*.json'))


@pytest.mark.parametrize('result_kind', ['known', 'known_with_state_drift', 'invalid'])
async def test_initial_author_result_cannot_enter_unwired_generic_finalization(tmp_path, monkeypatch, result_kind):
    from auto_agents_2.errors import InvalidStructuredResponse

    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = candidate_initial_repair.reserve_author(
        workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    candidates = workflow.authoring.candidates
    ref = CandidateRef.model_validate(record['candidate'])
    spec = CandidateSpec.model_validate(record['spec'])
    response = ImplementationMetadata(summary='Known response without managed author cleanup')
    hits, replacements = [], []

    async def returned(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        assert stage == 'implement' and Path(workspace) == Path(ref.source) and access.candidate == ref
        hits.append(access)
        if result_kind == 'invalid':
            raise InvalidStructuredResponse('Synthetic invalid response, not a native observation')
        if result_kind == 'known_with_state_drift':
            current = candidates.record(ref)
            current['spec']['sensitive_paths'] = []
            current['external_change'] = 'Preserve concurrent candidate control change'
            workflow.store.checkpoint(rid, candidates._key(ref.id), current)
            replacements.append(current)
        return response

    def forbidden(*args, **kwargs):
        pytest.fail('Unproved response must not enter generic finalization, recreate or reinstall')

    monkeypatch.setattr(workflow.agent, 'invoke', returned)
    for component, name in ((candidates, 'quiesce'), (candidates, 'seal_author'),
                            (candidates, 'precheck'), (candidates, 'create'), (workflow.environments, '_command')):
        monkeypatch.setattr(component, name, forbidden)

    async def generate():
        return await workflow.authoring.generate(spec, base, consumer['request'],
            initialization=consumer['baseline_initialization'])

    if result_kind == 'invalid':
        with pytest.raises(InvalidStructuredResponse):
            await generate()
    else:
        expected = 'managed author cleanup' if result_kind == 'known' else 'lease afterimage'
        with pytest.raises(StateConflict, match=expected):
            await generate()
    assert len(hits) == 1
    current = candidates.record(ref)
    assert current['status'] == 'WRITING' and current['ref'] == ref.model_dump()
    assert not current.get('author_seal') and not current.get('acceptance')
    if replacements:
        assert current == replacements[0]
    journal = workflow.store.get(rid, record['authoring_key'])
    assert journal == {**record['authoring'], 'status': 'dispatched', 'access': hits[0].model_dump()}
    operation = spec.operation + '/workspace/' + str(spec.generation)
    observed = workflow.store.get(rid, 'invocation/' + operation)
    if result_kind != 'invalid':
        assert observed['result'] == response.model_dump()
        assert workflow.artifacts.json(observed['artifact']) == response.model_dump()
    with pytest.raises(StateConflict):
        await generate()
    assert len(hits) == 1 and candidates.record(ref) == current
    assert workflow.store.get(rid, record['authoring_key']) == journal
    assert workflow.store.get(rid, 'invocation/' + operation) == observed
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, 'develop/task/T1') == consumer
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
