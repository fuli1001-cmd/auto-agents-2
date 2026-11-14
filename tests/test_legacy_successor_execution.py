"""Real historical T4 checks/review/publication interruption and drift cases."""
import asyncio
from pathlib import Path

import pytest
from test_legacy_successor_inspection import retained_case

from auto_agents_2.faults import StateConflict
from auto_agents_2.review_evidence import ReviewEvidence


@pytest.mark.parametrize('boundary', ['after_review', 'after_progress', 'before_publication', 'after_publication'])
async def test_historical_inspection_restarts_without_rechecking_or_reauthoring(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import legacy_successor_inspection as inspection
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    engine.convergence.observe(rid, 'T4', ['historical-prior-evaluation'], {'criteria': {'existing-contract': True}})
    advance, observe, complete = inspection._advance, engine.convergence.observe, ReviewEvidence.complete
    fired = []
    def cut():
        fired.append(True)
        raise asyncio.CancelledError('Owned inspection boundary completed before caller continuation')
    def after_review(*args, **kwargs):
        result = advance(*args, **kwargs)
        if boundary == 'after_review' and args[-1].get('phase') == 'reviewed' and not fired:
            cut()
        return result
    def after_progress(*args, **kwargs):
        result = observe(*args, **kwargs)
        if boundary == 'after_progress' and kwargs.get('receipt_context', {}).get('legacy_successor_inspection'):
            cut()
        return result
    def publication(service, run, key, checks, **kwargs):
        owned = any(name.startswith(case['key']) and name.endswith('/result') for name in kwargs.get('updates', {}))
        if owned and boundary == 'before_publication':
            cut()
        result = complete(service, run, key, checks, **kwargs)
        if owned and boundary == 'after_publication':
            cut()
        return result
    with monkeypatch.context() as patch:
        patch.setattr(inspection, '_advance', after_review)
        patch.setattr(engine.convergence, 'observe', after_progress)
        patch.setattr(ReviewEvidence, 'complete', publication)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    assert len(fired) == 1
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed checks/review/environment must not be repeated')
    monkeypatch.setattr(engine, '_checks', forbidden)
    monkeypatch.setattr(engine, '_environment', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    for _ in range(2):
        assert await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}}) == case['base']
    assert engine.store.get(rid, 'rounds/T4') == {'round': 1, 'stalled': 1, 'failure': ''}
    assert engine.agent.implementations == ['T3']
    assert engine.store.get(rid, 'develop/task/T4')['checks'][0]['tests'] == 1
    assert engine.store.get(rid, case['record']['input']['permit_key'])['outcome']['tasks']['T4']['status'] == 'verified'


@pytest.mark.parametrize('drift', ['integration', 'budget', 'origins', 'predecessor_state', 'predecessor', 'dispatch'])
async def test_completed_historical_inspection_refuses_unrelated_postimages(tmp_path, monkeypatch, drift):
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    saved = engine.store.get(rid, 'develop/task/T4')
    value = case['record']['input']
    changed = {}
    if drift == 'integration':
        path = Path(value['integration']) / 'part4.py'
        path.write_text('preserve terminal-time user change\n')
    else:
        name = {'budget': 'rounds/unrelated-origin', 'origins': 'task_origins',
            'predecessor_state': value['predecessor_state_key'], 'predecessor': value['predecessor_key'],
            'dispatch': value['completed_key']}[drift]
        body = {**engine.store.get(rid, name, {}), 'concurrent': True}
        engine.store.checkpoint(rid, name, body)
        changed[name] = body
    async def forbidden(*args, **kwargs):
        pytest.fail('A changed completed inspection cannot run any work')
    monkeypatch.setattr(engine, '_checks', forbidden)
    monkeypatch.setattr(engine, '_environment', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict):
        await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    assert engine.store.get(rid, 'develop/task/T4') == saved
    assert all(engine.store.get(rid, key) == body for key, body in changed.items())
    if drift == 'integration':
        assert path.read_text() == 'preserve terminal-time user change\n'
    assert engine.agent.implementations == ['T3'] and engine.store.get(rid, 'rounds/T4')['round'] == 1


@pytest.mark.parametrize('drift', ['report', 'runtime', 'other_task_review', 'request_task', 'preview_view'])
async def test_reviewed_historical_inspection_cannot_publish_changed_evidence(tmp_path, monkeypatch, drift):
    from copy import deepcopy

    from auto_agents_2 import legacy_successor_inspection as inspection
    from auto_agents_2.preview_evidence import PreviewEvidence
    from auto_agents_2.recovery import RecoveryNeeded
    from auto_agents_2.util import digest
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    advance = inspection._advance
    def pause(*args, **kwargs):
        value = advance(*args, **kwargs)
        if args[-1].get('phase') == 'reviewed':
            raise asyncio.CancelledError('Reviewed result persisted, terminal not published')
        return value
    with monkeypatch.context() as patch:
        patch.setattr(inspection, '_advance', pause)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    execution_key = case['key'] + '/execution'
    execution = engine.store.get(rid, execution_key)
    if drift == 'report':
        ref = execution['checks'][0]['report']
        report = engine.artifacts.root / ref['hash'][:2] / ref['hash']
        report.write_bytes(b'corrupt reviewed report')
    elif drift == 'runtime':
        monkeypatch.setattr(engine.environments, 'valid', lambda *args: False)
    elif drift == 'preview_view':
        monkeypatch.setattr(PreviewEvidence, 'context', lambda *args, **kwargs: {
            'preview_evidence': {'unreviewed_observation': 'fault injection; not browser evidence'}})
    else:
        execution = deepcopy(execution)
        if drift == 'other_task_review':
            review = engine.store.get(rid, 'develop/task/T3')['review']
            authority = engine.authority.receipt(rid, review)
            execution.update(review=review, review_binding={'request': digest(execution['request']),
                'review': digest(review), 'authority': authority,
                'invocation': engine.store.get(rid, 'invocation/' + authority['operation'])})
        else:
            execution['request']['task'] = case['plan'].tasks[2].model_dump()
            execution['review_binding']['request'] = digest(execution['request'])
        engine.store.checkpoint(rid, execution_key, execution)
    async def forbidden(*args, **kwargs):
        pytest.fail('Stale evidence cannot cause another author/check/review/install')
    monkeypatch.setattr(engine, '_checks', forbidden)
    monkeypatch.setattr(engine, '_environment', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    with pytest.raises((StateConflict, RecoveryNeeded)):
        await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    assert engine.store.get(rid, execution_key) == execution
    assert engine.store.get(rid, case['key'] + '/result') is None
    assert engine.store.get(rid, 'develop/task/T4') == case['saved']
    assert engine.store.get(rid, 'rounds/T4')['round'] == 1 and engine.agent.implementations == ['T3']
    if drift == 'report':
        assert report.read_bytes() == b'corrupt reviewed report'


@pytest.mark.parametrize('kind', ['checks', 'review'])
async def test_historical_refusal_replays_same_failure_without_work(tmp_path, monkeypatch, kind):
    from authority_review_fixtures import authority_review

    from auto_agents_2.recovery import RecoveryNeeded
    from auto_agents_2.workspace import WorkspaceManager
    checkpoint = WorkspaceManager.checkpoint
    if kind == 'checks':
        def historical_dependency(manager, work, ref, message):
            if ref == 'refs/aa2/fixture/four-parts':
                # This historical assertion passes on the old accepted tree
                # (part3=9) and fails after the separately scoped repair to3.
                (work / 'tests/test_4.py').write_text('from part3 import value\ndef test_dependency(): assert value == 9\n')
            return checkpoint(manager, work, ref, message)
        monkeypatch.setattr(WorkspaceManager, 'checkpoint', historical_dependency)
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    respond = engine.agent._respond
    async def reject(stage, context, schema, work, run, operation, fresh=False):
        if kind == 'review' and operation == case['key'] + '/review':
            return authority_review(context, approved=False, summary='Independent historical inspection refusal')
        return await respond(stage, context, schema, work, run, operation, fresh)
    monkeypatch.setattr(engine.agent, '_respond', reject)
    with pytest.raises(RecoveryNeeded) as first:
        await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
    assert first.value.failure.kind == kind
    saved = engine.store.get(rid, 'develop/task/T4')
    permit = engine.store.get(rid, case['record']['input']['permit_key'])
    counts = engine.store.task_origin_state(rid)
    assert saved['phase'] == 'rejected' and not saved.get('commit')
    assert permit['outcome']['tasks']['T4']['status'] == 'failed'
    async def forbidden(*args, **kwargs):
        pytest.fail('A terminal refusal cannot repeat checks, review, installation or authoring')
    monkeypatch.setattr(engine, '_checks', forbidden)
    monkeypatch.setattr(engine, '_environment', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    for _ in range(2):
        with pytest.raises(RecoveryNeeded) as repeated:
            await engine._task(rid, case['task'], case['base'], case['plan'], {'specification': {}})
        assert repeated.value.failure == first.value.failure
    assert engine.store.get(rid, 'develop/task/T4') == saved
    assert engine.store.get(rid, case['record']['input']['permit_key']) == permit
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == ['T3']


@pytest.mark.parametrize('gate', ['prototype', 'design'])
async def test_historical_inspection_keeps_human_and_design_gates_before_execution(tmp_path, monkeypatch, gate):
    from auto_agents_2.faults import ApprovalBoundary
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    async def forbidden(*args, **kwargs):
        pytest.fail('Missing original approval/design gates must stop before environment or checks')
    monkeypatch.setattr(engine, '_environment', forbidden)
    monkeypatch.setattr(engine, '_checks', forbidden)
    context = {'specification': {'frontend': True}} if gate == 'prototype' else {'specification': {}}
    if gate == 'design':
        def stale(*args, **kwargs):
            raise StateConflict('Controlled existing design gate refusal')
        monkeypatch.setattr(engine, '_task_design_context', stale)
    with pytest.raises(ApprovalBoundary if gate == 'prototype' else StateConflict):
        await engine._task(rid, case['task'], case['base'], case['plan'], context)
    assert engine.store.get(rid, case['key'] + '/execution') is None
    assert engine.store.get(rid, 'develop/task/T4') == case['saved']
    assert engine.store.get(rid, case['record']['input']['permit_key']) == case['record']['input']['permit']
    assert engine.agent.implementations == ['T3'] and engine.store.get(rid, 'rounds/T4')['round'] == 1
