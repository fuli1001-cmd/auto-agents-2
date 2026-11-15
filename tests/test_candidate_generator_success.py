"""A successful same-source inspection returns to ordinary task integration."""
from pathlib import Path

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.workspace import git


@pytest.mark.parametrize('fault', [None, 'success_transaction', 'after_success', 'after_integration'])
async def test_generator_inspection_publishes_success_then_ordinary_develop_integrates(tmp_path, monkeypatch, fault):
    import asyncio
    import sqlite3
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False, before_success=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    integration = engine.workspaces.allocate(rid, 'integration', base)
    if fault:
        put = engine.store._put
        observe = engine.convergence.observe
        integrate = engine.workspaces.integrate
        def rollback(db, run, name, value):
            put(db, run, name, value)
            if name.startswith('candidate-generator-recheck/') and name.endswith('/success'):
                raise sqlite3.IntegrityError('Interrupt task success transaction')
        def interrupted_progress(*args, **kwargs):
            result = observe(*args, **kwargs)
            if kwargs.get('receipt_context', {}).get('generator_inspection_success'):
                raise asyncio.CancelledError('Task result committed before returning to the batch')
            return result
        def interrupted_git(*args, **kwargs):
            integrate(*args, **kwargs)
            raise asyncio.CancelledError('Actual Git merge succeeded before develop/done')
        counts_before = engine.store.task_origin_state(rid)
        with monkeypatch.context() as patch:
            if fault == 'success_transaction':
                patch.setattr(engine.store, '_put', rollback)
                expected = sqlite3.IntegrityError
            elif fault == 'after_success':
                patch.setattr(engine.convergence, 'observe', interrupted_progress)
                expected = asyncio.CancelledError
            else:
                patch.setattr(engine.workspaces, 'integrate', interrupted_git)
                expected = asyncio.CancelledError
            with pytest.raises(expected):
                await engine._develop(rid, integration, plan, {})
        assert not engine.store.get(rid, 'develop/done')
        partial = engine.store.get(rid, 'develop/task/T1')
        if fault == 'success_transaction':
            assert partial == saved and engine.store.task_origin_state(rid) == counts_before
        else:
            assert partial['phase'] == 'accepted'
        async def forbidden(*args, **kwargs):
            pytest.fail('Handoff recovery must not repeat writer/check/review/environment calls')
        monkeypatch.setattr(engine.agent, 'invoke', forbidden)
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
        if fault == 'after_integration':
            def no_merge(*args, **kwargs):
                pytest.fail('Known Git postimage must reconcile without merging again')
            monkeypatch.setattr(engine.workspaces, 'integrate', no_merge)
    await engine._develop(rid, integration, plan, {})
    task = engine.store.get(rid, 'develop/task/T1')
    key = task['generator_inspection_success']
    result = engine.store.get(rid, key + '/success')
    assert task == result['consumer'] and task['phase'] == 'accepted'
    assert task['request'] == saved['request'] and task['contracts'] == saved['contracts']
    assert task['generation'] == saved['generation'] == 1
    assert task['candidate']['source'] == original.source and task['candidate']['directory_identity'] == original.directory_identity
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    assert data == result['candidate'] and 'generator_recheck' not in data
    assert data['generator_inspection_completed'] == key
    assert data['writer'] == result['inputs']['candidate']['writer']
    assert data['author_seal'] == result['inputs']['candidate']['author_seal']
    assert engine.store.get(rid, 'task_state/T1')['evidence'] == 'valid'
    assert engine.store.get(rid, 'develop/done') == ['T1']
    episode = engine.store.get(rid, key)
    permit = engine.store.get(rid, episode['permit_key'])
    assert permit == result['permit'] and permit['phase'] == 'completed'
    assert permit['outcome']['tasks']['T1']['status'] == 'verified'
    assert engine.store.get(rid, episode['cycle_key']) == result['cycle']
    assert git(integration, 'merge-base', '--is-ancestor', task['commit'], 'HEAD') == ''
    assert git(integration, 'rev-parse', 'HEAD^{tree}') == git(integration, 'rev-parse', task['commit'] + '^{tree}')
    assert (integration / 'package-lock.json').read_bytes() == (Path(original.source) / 'package-lock.json').read_bytes()
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    counts = engine.store.task_origin_state(rid)
    async def no_replay(*args, **kwargs):
        pytest.fail('Successful task replay must not repeat author/check/review or install commands')
    monkeypatch.setattr(engine.sandbox, 'spawn', no_replay)
    monkeypatch.setattr(engine.agent, 'invoke', no_replay)
    assert await engine._task(rid, plan.tasks[0], base, plan, {}) == task['commit']
    assert engine.store.task_origin_state(rid) == counts and engine.store.get(rid, key + '/success') == result


@pytest.mark.parametrize('drift', ['invocation', 'environment', 'checks', 'progress', 'budget', 'consumer'])
async def test_success_waiting_for_batch_rejects_changed_receipts_before_integration(tmp_path, monkeypatch, drift):
    from auto_agents_2 import task_batch
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.util import digest
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False, before_success=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    integration = engine.workspaces.allocate(rid, 'integration', base)
    collect = task_batch.collect_batch
    changed = {}
    async def waited(*args, **kwargs):
        outcomes = await collect(*args, **kwargs)
        task = engine.store.get(rid, 'develop/task/T1')
        key = task['generator_inspection_success']
        success = engine.store.get(rid, key + '/success')
        name = {'invocation': 'invocation/' + key + '/implementation-review',
                'environment': key + '/environment-result',
                'checks': success['inputs']['acceptance']['checks']['producer'],
                'progress': 'automation/observations/T1/' + digest(['generator-inspection-success', key]),
                'budget': 'rounds/T1', 'consumer': 'develop/task/T1'}[drift]
        value = engine.store.get(rid, name)
        if drift == 'invocation':
            value['identity'] = 'concurrent replacement'
        elif drift == 'consumer':
            value.pop('generator_inspection_success')
        else:
            value['concurrent'] = True
        engine.store.checkpoint(rid, name, value)
        changed.update(name=name, value=value)
        return outcomes
    monkeypatch.setattr(task_batch, 'collect_batch', waited)
    def forbidden(*args, **kwargs):
        pytest.fail('An early completed task with changed evidence cannot reach integration')
    monkeypatch.setattr(engine.workspaces, 'integrate', forbidden)
    with pytest.raises(StateConflict):
        await engine._develop(rid, integration, plan, {})
    assert changed and engine.store.get(rid, changed['name']) == changed['value']
    assert git(integration, 'rev-parse', 'HEAD') == base and not engine.store.get(rid, 'develop/done')
    assert engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['bytes', 'ignored', 'empty_directory', 'mode', 'progress'])
async def test_git_succeeded_before_done_cannot_adopt_user_or_receipt_drift(tmp_path, monkeypatch, drift):
    import asyncio

    from auto_agents_2.faults import StateConflict
    from auto_agents_2.util import digest
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False, before_success=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    integration = engine.workspaces.allocate(rid, 'integration', base)
    merge = engine.workspaces.integrate
    def cut(*args, **kwargs):
        merge(*args, **kwargs)
        raise asyncio.CancelledError('Actual merge finished; consumer completion has not committed')
    with monkeypatch.context() as patch:
        patch.setattr(engine.workspaces, 'integrate', cut)
        with pytest.raises(asyncio.CancelledError):
            await engine._develop(rid, integration, plan, {})
    task = engine.store.get(rid, 'develop/task/T1')
    key = task['generator_inspection_success']
    intent = engine.store.get(rid, key + '/integration')
    assert intent['phase'] == 'prepared' and not engine.store.get(rid, 'develop/done')
    head = git(integration, 'rev-parse', 'HEAD')
    counts = engine.store.task_origin_state(rid)
    if drift == 'bytes':
        (integration / 'calc.py').write_text('preserve user bytes\n')
    elif drift == 'ignored':
        (integration / '.ignored-output').write_bytes(b'preserve ignored user bytes')
    elif drift == 'empty_directory':
        (integration / 'user-empty').mkdir()
    elif drift == 'mode':
        (integration / 'calc.py').chmod(0o600)
    else:
        name = 'automation/observations/T1/' + digest(['generator-inspection-success', key])
        changed = {**engine.store.get(rid, name), 'concurrent': True}
        engine.store.checkpoint(rid, name, changed)
    async def no_execution(*args, **kwargs):
        pytest.fail('Drifted handoff must not invoke providers or formal commands')
    def no_merge(*args, **kwargs):
        pytest.fail('Drifted handoff must not merge or overwrite user changes')
    monkeypatch.setattr(engine.agent, 'invoke', no_execution)
    monkeypatch.setattr(engine.sandbox, 'spawn', no_execution)
    monkeypatch.setattr(engine.workspaces, 'integrate', no_merge)
    with pytest.raises(StateConflict):
        await engine._develop(rid, integration, plan, {})
    assert git(integration, 'rev-parse', 'HEAD') == head
    assert engine.store.get(rid, key + '/integration') == intent and not engine.store.get(rid, 'develop/done')
    assert engine.store.get(rid, 'develop/task/T1') == task and engine.store.task_origin_state(rid) == counts
    if drift == 'bytes':
        assert (integration / 'calc.py').read_text() == 'preserve user bytes\n'
    elif drift == 'ignored':
        assert (integration / '.ignored-output').read_bytes() == b'preserve ignored user bytes'
    elif drift == 'empty_directory':
        assert (integration / 'user-empty').is_dir()
    elif drift == 'mode':
        assert (integration / 'calc.py').stat().st_mode & 0o777 == 0o600
    else:
        assert engine.store.get(rid, name) == changed


@pytest.mark.parametrize('fault', ['after_git_source', 'prepared_intent'])
async def test_handoff_cannot_publish_stale_success_or_replace_sealed_intent(tmp_path, monkeypatch, fault):
    import asyncio
    from copy import deepcopy

    from auto_agents_2.faults import StateConflict
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False, before_commit=False, before_success=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    integration = engine.workspaces.allocate(rid, 'integration', base)
    merge = engine.workspaces.integrate
    def cut(*args, **kwargs):
        merge(*args, **kwargs)
        if fault == 'after_git_source':
            (Path(original.source) / 'calc.py').write_text('preserve candidate edit after Git\n')
        else:
            raise asyncio.CancelledError('Keep actual merged HEAD with prepared journal')
    with monkeypatch.context() as patch:
        patch.setattr(engine.workspaces, 'integrate', cut)
        with pytest.raises(StateConflict if fault == 'after_git_source' else asyncio.CancelledError):
            await engine._develop(rid, integration, plan, {})
    task = engine.store.get(rid, 'develop/task/T1')
    key = task['generator_inspection_success'] + '/integration'
    intent = engine.store.get(rid, key)
    assert intent['phase'] == 'prepared' and not engine.store.get(rid, 'develop/done')
    sealed = engine.store.get(rid, key + '/intent')
    head = git(integration, 'rev-parse', 'HEAD')
    if fault == 'prepared_intent':
        changed = deepcopy(intent)
        changed['before']['head'] = head
        engine.store.checkpoint(rid, key, changed)
    else:
        changed = intent
    async def no_execution(*args, **kwargs):
        pytest.fail('Refused handoff may not redo provider/check/environment calls')
    def no_merge(*args, **kwargs):
        pytest.fail('Refused handoff may not overwrite or merge again')
    monkeypatch.setattr(engine.agent, 'invoke', no_execution)
    monkeypatch.setattr(engine.sandbox, 'spawn', no_execution)
    monkeypatch.setattr(engine.workspaces, 'integrate', no_merge)
    with pytest.raises(StateConflict):
        await engine._develop(rid, integration, plan, {})
    assert engine.store.get(rid, key) == changed and engine.store.get(rid, key + '/intent') == sealed
    assert git(integration, 'rev-parse', 'HEAD') == head and not engine.store.get(rid, 'develop/done')
    assert engine.store.get(rid, 'develop/task/T1') == task and engine.agent.implementations == 1
    if fault == 'after_git_source':
        assert (Path(original.source) / 'calc.py').read_text() == 'preserve candidate edit after Git\n'


async def test_integration_snapshot_rejects_same_head_root_replacement_at_return(tmp_path, monkeypatch):
    import shutil

    from auto_agents_2 import candidate_task_handoff as handoff
    from auto_agents_2.faults import StateConflict
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch)
    integration = engine.workspaces.allocate(rid, 'integration', base)
    observe = handoff.observe_git
    calls = []
    moved = integration.with_name(integration.name + '-retained')
    def swapped(work, *args, **kwargs):
        result = observe(work, *args, **kwargs)
        if work == integration and args == ('rev-parse', 'HEAD'):
            calls.append(True)
            if len(calls) == 2:
                integration.rename(moved)
                shutil.copytree(moved, integration)
                (integration / 'unscanned-user.txt').write_text('preserve unscanned replacement\n')
        return result
    monkeypatch.setattr(handoff, 'observe_git', swapped)
    with pytest.raises(StateConflict, match='observed root/marker'):
        handoff.snapshot(engine, integration, base)
    assert moved.is_dir() and (integration / 'unscanned-user.txt').read_text() == 'preserve unscanned replacement\n'
    assert git(integration, 'rev-parse', 'HEAD') == base
