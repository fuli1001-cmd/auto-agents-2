"""Use a real separately issued delivery permission; exercise only launch guards."""
from copy import deepcopy

import pytest
from test_candidate_delivery_refusal import refused

from auto_agents_2.authoring import author_context
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.util import digest


async def prepared(tmp_path, monkeypatch):
    workflow, rid, (old_key, _), _ = await refused(tmp_path, monkeypatch, stop_after_authorization=False)
    with pytest.raises(StateConflict, match='successor reserved'):
        await workflow.start()
    authorization = workflow.store.get(rid, old_key + '/scope-successor-authorization')
    key = old_key + '/scope-successor/' + digest(authorization['permit'])
    consumer = workflow.store.get(rid, key)
    candidates = workflow.authoring.candidates
    spec = CandidateSpec.model_validate(consumer['spec'])
    from auto_agents_2.candidate_workspace import CandidateRef
    ref = candidates.create(spec, consumer['base'], parent=CandidateRef.model_validate(consumer['parent']))
    context = author_context(spec, consumer['request'])
    journal = {'version': 1, 'request': digest([spec.model_dump(), consumer['base'], context, consumer['parent']]),
        'candidate': ref.model_dump(), 'context': context, 'attempt': 'scope-writer-fixture', 'status': 'prepared'}
    journal_key = 'authoring/' + digest([spec.operation, spec.generation])
    workflow.store.checkpoint(rid, journal_key, journal)
    return workflow, rid, key, consumer, candidates, ref, journal_key, journal


@pytest.mark.parametrize('damage', [None, 'marker', 'permit', 'budget'])
async def test_delivery_scope_writer_revalidates_native_boundary_without_launch(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_delivery_successor import (
        require_native_call,
        reserve_author_call,
        reserve_native_call,
    )
    workflow, rid, key, consumer, candidates, ref, journal_key, journal = await prepared(tmp_path, monkeypatch)
    access = candidates.begin_write(ref, attempt='scope-writer-fixture')
    workflow.store.checkpoint(rid, journal_key, {**journal, 'status': 'dispatched', 'access': access.model_dump()})
    operation = consumer['spec']['operation'] + '/workspace/2'
    reserve_author_call(candidates, access, operation)
    native_key, native = 'candidate-dispatch/' + access.lease, {'status': 'reserved', 'input': 'scope-native-fixture'}
    reserve_native_call(candidates, access, operation, native_key, native)
    if damage == 'marker':
        data = candidates.record(ref)
        data['writer'].pop('scope_successor')
        data['spec']['contracts'].pop('delivery_scope_successor')
        workflow.store.checkpoint(rid, candidates._key(ref.id), data)
    elif damage == 'permit':
        permit = workflow.store.get(rid, consumer['permit'])
        workflow.store.checkpoint(rid, consumer['permit'], {**permit, 'phase': 'completed'})
    elif damage == 'budget':
        workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
    before = deepcopy(workflow.store.get(rid, key + '/writer'))
    if damage:
        with pytest.raises(StateConflict):
            require_native_call(candidates, access, operation)
    else:
        require_native_call(candidates, access, operation)
        with pytest.raises(StateConflict):
            reserve_author_call(candidates, access, operation)
    assert workflow.store.get(rid, key + '/writer') == before
    assert workflow.agent.repair_calls == 1 and workflow.store.get(rid, 'rounds/delivery')['round'] == 2


@pytest.mark.parametrize('boundary,damage', [('lease', 'authorization'), ('lease', 'refusal'),
    ('lease', 'research'), ('lease', 'verification'), ('lease', 'immutable_owner'),
    ('native', 'authorization'), ('native', 'refusal'), ('native', 'research'), ('native', 'verification')])
async def test_scope_reservation_continues_independent_receipts_at_lease_and_spawn(tmp_path, monkeypatch, boundary, damage):
    from auto_agents_2.candidate_delivery_successor import (
        require_native_call,
        reserve_author_call,
        reserve_native_call,
    )
    workflow, rid, key, consumer, candidates, ref, journal_key, journal = await prepared(tmp_path, monkeypatch)
    inputs = workflow.artifacts.json(workflow.store.get(rid, key + '/input'))
    if boundary == 'native':
        access = candidates.begin_write(ref, attempt='scope-writer-fixture')
        workflow.store.checkpoint(rid, journal_key, {**journal, 'status': 'dispatched', 'access': access.model_dump()})
        operation = consumer['spec']['operation'] + '/workspace/2'
        reserve_author_call(candidates, access, operation)
        reserve_native_call(candidates, access, operation, 'candidate-dispatch/' + access.lease, {'status': 'reserved', 'input': 'fixture'})
    if damage == 'authorization':
        slot, value = inputs['authorization'] + '/input', None
    elif damage == 'refusal':
        slot, value = inputs['previous_repair_key'] + '/scope-refusal', None
    elif damage == 'research':
        slot, value = 'provider_research', {'newer': 'different research'}
    elif damage == 'verification':
        slot, value = 'verify/candidate', {'newer': 'different consumer'}
    else:
        slot = candidates._key(ref.id)
        value = candidates.record(ref)
        value['spec']['contracts'].pop('delivery_scope_successor')
    workflow.store.checkpoint(rid, slot, value)
    before = deepcopy(candidates.record(ref))
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict):
        if boundary == 'lease':
            candidates.begin_write(ref, attempt='scope-writer-fixture')
        else:
            require_native_call(candidates, access, operation)
    assert workflow.store.get(rid, slot) == value
    assert candidates.record(ref) == before
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 2
