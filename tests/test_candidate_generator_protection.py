"""Independent lock protection remains on the real source and grants no install."""
import asyncio
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_candidate_generator_recheck import dispatched

from auto_agents_2.authoring import ProtectionRejected
from auto_agents_2.candidate_generator_protection import protect
from auto_agents_2.candidate_generator_recheck import run_generator
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


async def successful(tmp_path, monkeypatch, *, browser_package=False, shared_cache_root=None, browser_native=False, metadata_runtime=False):
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True, browser_package=browser_package, shared_cache_root=shared_cache_root, browser_native=browser_native, metadata_runtime=metadata_runtime)
    command = engine.environments._command
    async def execute(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', execute)
    key, result = await run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    ref = CandidateRef.model_validate(result['candidate'])
    return engine, rid, plan, base, original, saved, key, ref


@pytest.mark.parametrize('boundary', [None, 'rejected', 'after_observation', 'unknown'])
async def test_generator_protection_same_source_recovery_and_no_execution(tmp_path, monkeypatch, boundary):
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    counts = engine.store.task_origin_state(rid)
    invoke = engine.agent.invoke
    calls = []
    async def observe(stage, context, schema, workspace, run, operation, *args, **kwargs):
        if operation == 'candidate-protection/' + ref.id + '/' + ref.seal['hash']:
            access = kwargs['access']
            assert access.mode == 'read_only' and access.purpose == 'protection_review' and not access.lease
            assert access.candidate == ref and workspace == Path(original.source)
            assert [workspace.stat().st_dev, workspace.stat().st_ino] == original.directory_identity
            calls.append(operation)
        return await invoke(stage, context, schema, workspace, run, operation, *args, **kwargs)
    monkeypatch.setattr(engine.agent, 'invoke', observe)
    if boundary == 'rejected':
        respond = engine.agent._respond
        async def reject(stage, context, *args, **kwargs):
            if context.get('candidate_seal') == ref.seal:
                return authority_review(context, approved=False, summary='Reject this exact generated lock')
            return await respond(stage, context, *args, **kwargs)
        monkeypatch.setattr(engine.agent, '_respond', reject)
    if boundary in {'after_observation', 'unknown'}:
        observation = engine.authoring.protection_observation
        async def interrupted(*args, **kwargs):
            if boundary == 'after_observation':
                await observation(*args, **kwargs)
            raise asyncio.CancelledError('Protection boundary interrupted')
        with monkeypatch.context() as patch:
            patch.setattr(engine.authoring, 'protection_observation', interrupted)
            with pytest.raises(asyncio.CancelledError):
                await protect(engine, rid, key)
    if boundary == 'unknown':
        with pytest.raises(StateConflict, match='unknown'):
            await protect(engine, rid, key)
        assert calls == []
    elif boundary == 'rejected':
        for _ in range(2):
            with pytest.raises(ProtectionRejected):
                await protect(engine, rid, key)
        assert len(calls) == 1
    else:
        receipt = await protect(engine, rid, key)
        assert await protect(engine, rid, key) == receipt
        assert len(calls) == 1
        proof = engine.artifacts.json(receipt)
        assert proof['approved'] and proof['seal'] == ref.seal and proof['candidate'] == ref.id
    data = engine.authoring.candidates.record(ref)
    assert data['status'] == 'PRECHECKED' and not data.get('execution_gate') and not data.get('acceptance')
    assert data['writer']['status'] == 'cleaned' and data['author_seal'] == engine.store.get(rid, key)['candidate_record']['author_seal']
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.store.task_origin_state(rid) == counts
    assert engine.agent.implementations == 1
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(ref, [])
    with pytest.raises(StateConflict):
        engine.authoring.candidates.accept(ref, {'output_protocol': 'workspace-files-v1', 'summary': 'No formal evidence'})
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'


@pytest.mark.parametrize('drift', ['authority', 'permit', 'cycle', 'budget', 'writer', 'source', 'receipt'])
async def test_protection_result_cannot_publish_over_changed_episode(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    value = engine.store.get(rid, key)
    observe = engine.authoring.protection_observation
    changed = {}
    async def race(*args, **kwargs):
        result = await observe(*args, **kwargs)
        if drift == 'source':
            (Path(ref.source) / 'package-lock.json').write_text('preserve concurrent lock')
            changed['source'] = True
        elif drift == 'receipt':
            proof = {**result[1], 'candidate': 'another-candidate'}
            changed['receipt'] = True
            return engine.artifacts.put(proof, 'candidate_protection_review'), *result[1:]
        else:
            name = {'authority': 'clarify', 'permit': value['permit_key'], 'cycle': value['cycle_key'],
                    'budget': 'rounds/unrelated', 'writer': engine.authoring.candidates._key(ref.id)}[drift]
            data = engine.store.get(rid, name, {})
            if drift == 'writer':
                data['writer']['concurrent'] = True
            else:
                data['concurrent'] = True
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(data))
            changed[name] = data
        return result
    monkeypatch.setattr(engine.authoring, 'protection_observation', race)
    with pytest.raises(StateConflict):
        await protect(engine, rid, key)
    assert changed and engine.store.get(rid, key + '/protection')['phase'] == 'launched'
    data = engine.authoring.candidates.record(ref)
    assert not data.get('protection_observation') and not data.get('gates') and not data.get('execution_gate')
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1
    assert engine.store.get(rid, 'invocation/candidate-protection/' + ref.id + '/' + ref.seal['hash'])['result']
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve concurrent lock'
    elif drift != 'receipt':
        assert all(engine.store.get(rid, name) == row for name, row in changed.items())


async def test_production_success_recheck_reaches_ci_but_not_final_environment(tmp_path, monkeypatch):
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True, metadata_runtime=True)
    environment = engine.store.get(rid, 'candidate-environment/' + original.id)
    command = engine.environments._command
    async def execute(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', execute)
    with pytest.raises(StateConflict, match='Generator environment prepared'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    record = engine.store.get(rid, data['generator_recheck'] + '/protection')
    assert record['phase'] == 'approved' and data['gates']['protection'] == record['receipt']
    assert data['ref']['source'] == original.source and data['ref']['directory_identity'] == original.directory_identity
    assert engine.store.get(rid, 'candidate-environment/' + original.id) == environment
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    node = engine.store.get(rid, data['generator_recheck'] + '/node-ci')
    assert engine.store.get(rid, data['generator_recheck'] + '/environment')['phase'] == 'completed'
    assert node['phase'] == 'completed' and node['material']['record']['browser_preparation'] == 'pending'
    assert data['execution_gate'] == record['receipt'] and not data.get('acceptance')
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(CandidateRef.model_validate(data['ref']), [])


@pytest.mark.parametrize('substitute', ['operation', 'request', 'other_task'])
async def test_cached_complete_other_protection_invocation_is_rejected_without_provider(tmp_path, monkeypatch, substitute):
    from copy import deepcopy

    from test_candidate_workspace import sealed

    from auto_agents_2.authoring import protection_request
    from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess
    from auto_agents_2.models import ReviewResult
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    async def before_invocation(*args, **kwargs):
        raise asyncio.CancelledError('Owned request persisted; no review response yet')
    with monkeypatch.context() as patch:
        patch.setattr(engine.authoring, 'protection_observation', before_invocation)
        with pytest.raises(asyncio.CancelledError):
            await protect(engine, rid, key)
    own = engine.store.get(rid, key + '/protection')
    target = ref
    if substitute == 'other_task':
        spec = CandidateSpec(run=rid, operation='other-task-author', stage='implement', purpose='implementation',
            task='another-task', origin='another-task', generation=1, allowed_paths=['*'])
        target = engine.authoring.candidates.create(spec, base)
        target = sealed(engine.authoring.candidates, target,
            lambda work: (work / 'package.json').write_text('{"name":"other-task","version":"1.0.0"}'))
        engine.authoring.candidates.precheck(target)
        _, _, request = protection_request(engine.authoring.candidates, target, {'task': {'id': 'another-task'}})
    else:
        request = deepcopy(own['request'])
        if substitute == 'request':
            request['project'] = {'description': 'A different controller request on the same source'}
    operation = own['operation'] if substitute == 'request' else 'other-task-protection-observation'
    result = await engine.authoring.agent.invoke('review', request, ReviewResult, Path(target.source), rid,
        operation, fresh=True, access=WorkspaceAccess(mode='read_only', purpose='protection_review',
                                                     candidate=target, input_seal=target.seal))
    assert result.approved
    foreign = engine.store.get(rid, 'invocation/' + operation)
    proof = engine.authority.receipt(rid, result.model_dump())
    assert proof['operation'] == operation and proof['reviewed_changes'] == request['candidate_changes']
    engine.store.checkpoint(rid, 'invocation/' + own['operation'], foreign)
    async def forbidden(*args, **kwargs):
        pytest.fail('A mismatched cached invocation must refuse without calling a provider again')
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='Protection|protection'):
        await protect(engine, rid, key)
    assert engine.store.get(rid, 'invocation/' + own['operation']) == foreign
    assert engine.store.get(rid, key + '/protection') == own
    current = engine.authoring.candidates.record(ref)
    assert not current.get('protection_observation') and not current.get('gates') and not current.get('execution_gate')
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1 and engine.agent.implementations == 1
