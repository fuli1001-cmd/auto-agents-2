"""Actual pre-agent Engine hook, without native/model or new source editing."""
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2.candidate_initial_repair import (
    dispatch_scope,
    reserve_author,
    reserve_author_call,
    reserve_writer,
)
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ImplementationMetadata


@pytest.mark.parametrize('drift', ['scope_missing', 'origin', 'request'])
async def test_actual_engine_last_await_refuses_changed_initial_repair_call(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    workflow.store.checkpoint(rid, record['authoring_key'], {
        **record['authoring'], 'status': 'dispatched', 'access': access.model_dump()})
    reserve_author_call(workflow.authoring.candidates, access, operation)
    boundary, reached = workflow._storage_boundary, []
    actual_contexts = []
    prepare_context = workflow._prepare_invocation_context

    def capture_actual(stage, context, schema, work, run, op, workspace_access=None):
        result = prepare_context(stage, context, schema, work, run, op, workspace_access)
        if stage == 'implement' and op == operation and not actual_contexts:
            actual_contexts.append(result[0])
        return result

    async def changed_after_await(*args, **kwargs):
        await boundary(*args, **kwargs)
        if drift == 'origin':
            workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
        if drift == 'request':
            actual_contexts[0]['unapproved'] = 'Preserve actual request changed after storage await'
        reached.append(True)

    async def forbidden(*args, **kwargs):
        pytest.fail('Changed or unowned initial repair must never call the agent')
    monkeypatch.setattr(workflow, '_storage_boundary', changed_after_await)
    monkeypatch.setattr(workflow, '_prepare_invocation_context', capture_actual)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    context = record['authoring']['context']
    if drift == 'scope_missing':
        with pytest.raises(StateConflict, match='owning call scope'):
            await workflow._invoke('implement', context, ImplementationMetadata, Path(ref.source), rid,
                operation, fresh=True, interactive_retry=False, workspace_access=access)
    else:
        with dispatch_scope(workflow, access, operation):
            with pytest.raises(StateConflict):
                await workflow._invoke('implement', context, ImplementationMetadata, Path(ref.source), rid,
                    operation, fresh=True, interactive_retry=False, workspace_access=access)
    assert reached == ([] if drift == 'scope_missing' else [True])
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    if drift == 'origin':
        assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}


async def test_actual_router_final_preparation_drift_has_zero_native_spawn(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.transports import CodexTransport
    from auto_agents_2.util import digest
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    workflow.store.checkpoint(rid, record['authoring_key'], {
        **record['authoring'], 'status': 'dispatched', 'access': access.model_dump()})
    reserve_author_call(workflow.authoring.candidates, access, operation)
    assert workflow.store.get(rid, 'skills/policy') is None  # Explicit historical test admission, not stripped.
    native = workflow.store.root / 'no-launch-native'
    native.mkdir()
    transport = CodexTransport()
    monkeypatch.setattr(transport, 'native_home', lambda _: native)
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports={'codex': transport})
    effective = {'kind': 'codex', 'provider': 'codex', 'binary': '/usr/bin/false', 'model': 'EXAMPLE_MODEL',
        'effort': 'high', 'native_profile': '', 'level': 'fixture', 'prompt_profile': '', 'args': [],
        'environment': {'CODEX_HOME': str(native)}, 'fingerprint': digest('no-launch-initial-repair-boundary')}
    monkeypatch.setattr(router, 'effective', lambda *args: effective)
    monkeypatch.setattr(router, '_prepare_context', lambda *args: SimpleNamespace(
        payload={'fixture': 'Initial repair transport boundary'}, version='fixture-inline', purpose='implement',
        selections=[], reference_map={}))
    argv, reached = transport.argv, []

    def changed_after_preparation(*args, **kwargs):
        result = argv(*args, **kwargs)
        workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
        reached.append(True)
        return result

    async def no_spawn(*args, **kwargs):
        pytest.fail('Unqualified changed author must refuse before any native process')
    monkeypatch.setattr(transport, 'argv', changed_after_preparation)
    monkeypatch.setattr(router.sandbox, 'spawn', no_spawn)
    context, schema = workflow._prepare_invocation_context('implement', record['authoring']['context'],
        ImplementationMetadata, Path(ref.source), rid, operation, access)
    with dispatch_scope(workflow, access, operation):
        with pytest.raises(StateConflict):
            await router.invoke('implement', context, schema, Path(ref.source), rid, operation, fresh=True, access=access)
    assert reached == [True]
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}
    assert not list((workflow.store.root / 'processes').glob('*.json'))


async def test_guarded_semantic_call_and_cache_never_redispatch_without_owner(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    workflow.store.checkpoint(rid, record['authoring_key'], {
        **record['authoring'], 'status': 'dispatched', 'access': access.model_dump()})
    reserve_author_call(workflow.authoring.candidates, access, operation)
    calls = []

    async def response(stage, context, schema, work, run, op, fresh=False, *, access=None):
        assert stage == 'implement' and work == Path(ref.source) and op == operation
        calls.append(True)
        return ImplementationMetadata(summary='Synthetic protocol response; no source edits or native qualification')

    monkeypatch.setattr(workflow.agent, 'invoke', response)
    with dispatch_scope(workflow, access, operation):
        first = await workflow._invoke('implement', record['authoring']['context'], ImplementationMetadata,
            Path(ref.source), rid, operation, fresh=True, interactive_retry=False, workspace_access=access)
        again = await workflow._invoke('implement', record['authoring']['context'], ImplementationMetadata,
            Path(ref.source), rid, operation, fresh=True, interactive_retry=False, workspace_access=access)
    assert first == again and calls == [True]
    with pytest.raises(StateConflict, match='owning call scope'):
        await workflow._invoke('implement', record['authoring']['context'], ImplementationMetadata,
            Path(ref.source), rid, operation, fresh=True, interactive_retry=False, workspace_access=access)
    assert calls == [True] and workflow.store.get(rid, 'rounds/T1')['round'] == 2
