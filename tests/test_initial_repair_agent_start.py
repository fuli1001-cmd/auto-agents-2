"""Actual Engine input is frozen before the agent; lost proof never reissues it."""
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2 import candidate_initial_repair
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ImplementationMetadata


async def reservation(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = candidate_initial_repair.reserve_author(
        workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    return workflow, rid, base, consumer, record


@pytest.mark.parametrize('cache_loss', ['missing', 'null'])
async def test_actual_agent_start_freezes_request_schema_identity_and_refuses_lost_cache_replay(tmp_path, monkeypatch, cache_loss):
    workflow, rid, base, consumer, record = await reservation(tmp_path, monkeypatch)
    ref = CandidateRef.model_validate(record['candidate'])
    spec = CandidateSpec.model_validate(record['spec'])
    calls = []

    async def completed(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        calls.append((deepcopy(context), schema.model_json_schema(), access))
        assert Path(workspace) == Path(ref.source)
        return ImplementationMetadata(summary='Recorded response, no completion authority')

    monkeypatch.setattr(workflow.agent, 'invoke', completed)
    with pytest.raises(StateConflict, match='typed completion handover'):
        await workflow.authoring.generate(spec, base, consumer['request'],
            initialization=consumer['baseline_initialization'])
    assert len(calls) == 1
    key = consumer['initial_resolution_repair']
    start = workflow.store.get(rid, key + '/agent-start')
    operation = spec.operation + '/workspace/' + str(spec.generation)
    invocation = workflow.store.get(rid, 'invocation/' + operation)
    assert start['request'] == calls[0][0] and start['schema'] == calls[0][1]
    assert start['identity'] == invocation['identity']
    assert start['access'] == calls[0][2].model_dump()
    assert start['transport_identity'] is None  # Explicit synthetic shared adapter.
    assert workflow.store.get(rid, key + '/call-preparation')['operation'] == operation
    with pytest.raises(StateConflict, match='immutable'):
        workflow.store.checkpoint(rid, key + '/agent-start', {**start, 'identity': 'unrelated'})
    if cache_loss == 'null':
        workflow.store.checkpoint(rid, 'invocation/' + operation, None)
    else:
        from auto_agents_2.state_codec import delete_query_db
        with workflow.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?',
                (rid, 'invocation/' + operation))
    data = workflow.authoring.candidates.record(ref)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        with candidate_initial_repair.dispatch_scope(workflow, calls[0][2], operation):
            with pytest.raises(StateConflict, match='cleared|already started'):
                await workflow._invoke('implement', record['authoring']['context'], ImplementationMetadata,
                    Path(ref.source), rid, operation, fresh=True, interactive_retry=False, workspace_access=calls[0][2])
    assert len(calls) == 1 and workflow.store.get(rid, 'invocation/' + operation) is None
    assert workflow.store.get(rid, key + '/agent-start') == start
    assert workflow.authoring.candidates.record(ref) == data
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('drift', ['origin', 'request'])
async def test_actual_agent_start_publication_checks_original_inputs_inside_begin(tmp_path, monkeypatch, drift):
    from auto_agents_2.state_connection import StateConnection

    workflow, rid, base, consumer, record = await reservation(tmp_path, monkeypatch)
    start = candidate_initial_repair.record_agent_start
    execute = StateConnection.execute
    armed, changes, requests = [], [], []

    def before_start(*args, **kwargs):
        armed.append(True)
        requests.append(args[2])
        return start(*args, **kwargs)

    def before_begin(db, sql, *args, **kwargs):
        if sql == 'BEGIN IMMEDIATE' and armed and not changes:
            changes.append(True)
            if drift == 'origin':
                workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 9, 'stalled': 7})
            else:
                requests[0]['unapproved'] = 'Preserve actual final outgoing context mutation'
        return execute(db, sql, *args, **kwargs)

    async def forbidden(*args, **kwargs):
        pytest.fail('Start publication drift must not reach the actual agent')

    monkeypatch.setattr(candidate_initial_repair, 'record_agent_start', before_start)
    monkeypatch.setattr(StateConnection, 'execute', before_begin)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            consumer['request'], initialization=consumer['baseline_initialization'])
    assert armed == [True] and changes == [True]
    assert workflow.store.get(rid, consumer['initial_resolution_repair'] + '/agent-start') is None
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    if drift == 'origin':
        assert workflow.store.get(rid, 'rounds/new-origin') == {'round': 9, 'stalled': 7}
    else:
        assert requests[0]['unapproved'] == 'Preserve actual final outgoing context mutation'


async def test_missing_call_preparation_cannot_be_inferred_to_mean_agent_never_started(tmp_path, monkeypatch):
    from auto_agents_2.state_codec import put_wire_db
    workflow, rid, base, consumer, record = await reservation(tmp_path, monkeypatch)
    key = consumer['initial_resolution_repair']
    storage = workflow._storage_boundary
    cuts = []

    async def lost(*args, **kwargs):
        await storage(*args, **kwargs)
        assert workflow.store.get(rid, key + '/call-preparation') is not None
        with workflow.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            put_wire_db(db, rid, key + '/call-preparation', 'null')
        cuts.append(True)

    async def forbidden(*args, **kwargs):
        pytest.fail('Unknown or lost call preparation must not start an agent')

    monkeypatch.setattr(workflow, '_storage_boundary', lost)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='original preparation'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            consumer['request'], initialization=consumer['baseline_initialization'])
    assert cuts == [True]
    assert workflow.store.get(rid, key + '/call-preparation') is None
    assert workflow.store.get(rid, key + '/agent-start') is None
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
